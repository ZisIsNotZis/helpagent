"""Legacy CLI controls use synthetic evidence; the real T16 archive is untouched."""
import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from bench.delivery_record import RECORD_KIND, RECORD_VERSION, tree_digest_of
from bench.external_driver import DRIVER, SHAPE_SOURCES, python_receipt, run_shape, summarize
from bench.probes.retention_replay import tree_fingerprint

ROOT = Path(__file__).resolve().parents[2]


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return sha(path.read_bytes())


@pytest.fixture
def archive(tmp_path):
    by_role = {"early": b"pass\n", "terminal": b"fail\n"}
    history = tmp_path / "history"
    local = tmp_path / "approved.py"
    marker = tmp_path / "approved-runs"
    foreign_marker = tmp_path / "foreign-ran"
    local.write_text(f"import sys\nfrom pathlib import Path\n"
                     f"with Path({str(marker)!r}).open('a') as f: f.write('1')\n"
                     f"value = (Path(sys.argv[1]) / 'pkg.py').read_bytes()\n"
                     f"print(value.hex())\nraise SystemExit(value != b'pass\\n')\n", encoding="utf-8")
    pair = {"kind": RECORD_KIND, "version": RECORD_VERSION}
    scratch = tmp_path / "oracle-caller-recorded"
    scratch.mkdir()
    rows, grades = [], {}
    for seq, (role, candidate) in enumerate(by_role.items(), 1):
        files = {"README.md": b"unchanged\n", "pkg.py": candidate}
        view = {"implementation": tree_fingerprint(files), "sequence": seq, "origin": f"toy:write:{seq}"}
        decision = {"cutoff": seq, "retained": [{**view, "visibility": "visible", "files": [
            {"path": p, "sha256": sha(raw), "bytes_base64": base64.b64encode(raw).decode(), "deleted": False}
            for p, raw in files.items()]}]}
        decision_file = f"toy-cutoff-{seq}.json"
        rows.append({"cutoff": seq, "decision_file": decision_file, "last_retained_revision": view,
                     "decision_sha256": dump(history / "replay" / decision_file, decision)})
        grade = grades[role] = tmp_path / f"{role}-old-grade"
        work = grade / "work" / "T-00-fixture" / "repo"
        work.mkdir(parents=True)
        (work / "README.md").write_bytes(files["README.md"])
        (grade / "candidate.py").write_bytes(candidate)
        dump(grade / "manifest.json", {"target": "pkg.py", "task": "T-00-fixture", "source_sha256": sha(candidate)})

        name = "retained" if role == "early" else "terminal"
        assigned = "grade/retained" if role == "early" else "grade/repo"
        path = tmp_path / "companion" / assigned
        path.mkdir(parents=True)
        for p, raw in files.items():
            (path / p).write_bytes(raw)
        observed = run_shape(local, path, 10, "declared", scratch)
        assert observed["ran"] and observed["exit"] == seq - 1
        judge = {"script": str(local), "script_sha256": sha(local.read_bytes()), "driver": DRIVER,
                 "shape_mode": "declared-only", "shape_source": SHAPE_SOURCES["declared-only"],
                 "assignment_tree": assigned, "timeout_s": 10, "python": python_receipt(),
                 "readings": [observed], "aggregate": summarize([observed])}
        pair["delivered" if role == "early" else "rejected"] = {
            "candidate": name, "tree": assigned, "tree_sha256_by_path": tree_digest_of(path), "judge": judge}

    marker.unlink()  # the count from each CLI run is independent of receipt production
    historic = {"purpose": "delivery view: last visible revision, certifiable selection or explicit unverified, evidence gaps",
                "authentication": "none; caller-supplied offline fixture, authenticated=False throughout",
                "cases": [{"case": "toy", "input_trajectory_sha256": sha(b"control"), "checkpoints": rows}]}
    # The old format can say anything. This never authorizes an executable or a red verdict.
    rows[-1]["external"] = {"exit": 1, "argv": [sys.executable, "-c", f"open({str(foreign_marker)!r}, 'w').close()"],
                            "cwd": str(tmp_path)}
    return historic, history / "delivery.json", pair, tmp_path / "companion/delivery.json", grades, local, marker, foreign_marker


@pytest.mark.parametrize("case, expected", [
    ("fixed-driver-pair", (2, "verified", "verified", "could-not-run")),
    ("a-missing-terminal-receipt", (2, "verified", "could-not-run", "could-not-run")),
    ("b-single-byte-change", (1, "contradicted", "could-not-run", "could-not-run")),
    ("c-unbacked-positive", (2, "verified", "verified", "could-not-run")),
    ("d-unknown-kind", (2,)),
    ("opt-in-required", (2,)),
    ("old-argv-not-executed", (2, "verified", "could-not-run", "could-not-run")),
    ("conflicting-fixed-driver-exit", (1, "verified", "contradicted", "could-not-run")),
    ("mismatched-fixed-driver-assignment", (1, "verified", "contradicted", "could-not-run")),
    ("archive-cannot-widen-v2-recipe", (2, "verified", "could-not-run", "could-not-run")),
    ("archive-attached-executable", (2, "verified", "could-not-run", "could-not-run")),
])
def test_legacy_cli(tmp_path, archive, case, expected):
    old, record, pair, judge_record, grades, local, marker, foreign_marker = archive
    terminal = pair["rejected"]["judge"]
    if case == "a-missing-terminal-receipt":
        terminal["readings"].clear()
    elif case == "b-single-byte-change":
        (grades["early"] / "candidate.py").write_bytes(b"mass\n")
    elif case == "c-unbacked-positive":
        old["selected_anywhere"] = True
        old["cases"][0]["checkpoints"][0].update(early_positive_at_selection=True, product_claim_granted=True)
        old["cases"][0]["checkpoints"][-1]["terminal_frozen_gate_green"] = True
    elif case == "d-unknown-kind":
        old["kind"] = "unknown-with-legacy-looking-fields"
    elif case == "conflicting-fixed-driver-exit":
        terminal["readings"][0].update(exit=0, green=True)
        terminal["aggregate"] = summarize(terminal["readings"])
    elif case == "mismatched-fixed-driver-assignment":
        pair["rejected"]["tree_sha256_by_path"] = pair["delivered"]["tree_sha256_by_path"]
    elif case == "archive-cannot-widen-v2-recipe":
        terminal["readings"][0]["argv"] = old["cases"][0]["checkpoints"][-1]["external"]["argv"]
    elif case == "archive-attached-executable":
        attached = record.parent / "attached-judge.py"
        attached.write_bytes(local.read_bytes())
        local = attached
        for arm in (pair["delivered"], pair["rejected"]):
            arm["judge"]["script"] = str(local)
            arm["judge"]["readings"][0]["argv"][1] = str(local)

    dump(record, old)
    dump(judge_record, pair)
    report = tmp_path / "check.json"
    argv = [sys.executable, "-B", str(ROOT / "bench/delivery_check.py"), "--record", str(record), "--report", str(report)]
    if case != "opt-in-required":
        argv += ["--legacy-case", "toy", "--legacy-early-grade", str(grades["early"]),
                 "--legacy-terminal-grade", str(grades["terminal"])]
    if case not in {"opt-in-required", "old-argv-not-executed"}:
        argv += ["--legacy-judge-record", str(judge_record), "--trusted-judge", str(local),
                 "--trusted-judge-sha256", sha(local.read_bytes())]
    inputs = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    done = subprocess.run(argv, capture_output=True, timeout=30, cwd=ROOT,
                          env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.stderr == b"", done.stderr
    rv = json.loads(report.read_bytes())
    actual = (done.returncode, *(q["outcome"] for q in rv["questions"]))
    print(case, actual, flush=True)
    assert actual == expected, (done.stdout, rv)
    assert all(p.read_bytes() == raw for p, raw in inputs.items())
    assert not foreign_marker.exists()
    if case in {"fixed-driver-pair", "c-unbacked-positive", "conflicting-fixed-driver-exit"}:
        assert marker.read_bytes() == b"11"
        assert [r["shapes"][0]["exit"] for r in rv["questions"][1]["candidates"].values()] == [0, 1]
    else:
        assert not marker.exists()  # refuse before any of the two checks execute
    if len(expected) > 1:
        assert set(rv["questions"][2]["facts"].values()) == {"unknown"}
    else:
        assert rv["problems"] == ["unsupported delivery record kind or version"]
