"""The record is evidence, never permission to execute a judge."""
import hashlib
import json

import pytest

from bench.delivery_check import evaluate
from bench.delivery_record import RECORD_KIND, RECORD_VERSION, manifest_sha256
from bench.external_driver import DRIVER, SHAPE_SOURCES, _oracle_invocation, python_receipt, summarize


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("case", ["approved", "declared-only", "no-pin", "no-judge", "missing",
                                  "foreign", "changed", "argv", "neutral-argv", "runtime", "timeout", "tree", "link"])
def test_replay_authority(tmp_path, case):
    out = tmp_path / "out"
    tree = out / "grade/repo"
    tree.mkdir(parents=True)
    (tree / "value").write_bytes(b"42")
    marker = tmp_path / "ran"
    script = tmp_path / "judge.py"
    source = ("import sys\nfrom pathlib import Path\n"
              f"with Path({str(marker)!r}).open('a') as f: f.write('1')\n"
              "assert (Path(sys.argv[1]) / 'value').read_bytes() == b'42'\n"
              "sys.stdout.buffer.write(bytes((255, 13, 10)))\n").encode()
    script.write_bytes(source)
    pin = {"trusted_judge": script, "trusted_sha256": sha(source)}
    manifest = {"value": {"size": 2, "sha256": sha(b"42")}}
    scratch = tmp_path / "oracle-caller-original"
    mode = "declared-only" if case == "declared-only" else "both"
    readings = []
    for shape in (["declared"] if mode == "declared-only" else ["declared", "neutral"]):
        assigned = scratch / "app_12345678" / "tree"
        readings.append({"shape": shape, "argv": _oracle_invocation(script, assigned, shape),
                         "tree_arg": str(assigned), "cwd": str(scratch / "run_abcdabcd"),
                         "assignment_sha256": manifest_sha256(manifest),
                         "ran": True, "green": True, "exit": 0,
                         "streams": {"stdout": {"size": 3, "sha256": sha(bytes((255, 13, 10)))},
                                     "stderr": {"size": 0, "sha256": sha(b"")}}})
    judge = {"assignment_tree": "grade/repo", "script": str(script), "driver": DRIVER,
             "script_sha256": sha(source), "shape_mode": mode, "shape_source": SHAPE_SOURCES[mode],
             "timeout_s": 5, "python": python_receipt(), "aggregate": summarize(readings), "readings": readings}
    delivered = {"candidate": "terminal", "tree": "grade/repo", "tree_sha256_by_path": manifest, "judge": judge}
    record = {"kind": RECORD_KIND, "version": RECORD_VERSION, "delivered": delivered,
              "selection": {"chosen": "terminal", "enabled": False, "basis": None}, "rejected": None}
    if case == "no-pin":
        pin = {}
    elif case == "no-judge":
        delivered["judge"] = None
    elif case == "missing":
        script.unlink()
    elif case == "foreign":
        foreign = tmp_path / "foreign.py"
        foreign.write_bytes(source)
        judge["script"] = str(foreign)
        for r in readings:
            r["argv"] = _oracle_invocation(foreign, assigned, r["shape"])
    elif case == "changed":
        script.write_bytes(source + b"# changed\n")
    elif case in {"argv", "neutral-argv"}:
        readings[int(case == "neutral-argv")]["argv"][2] = source.decode()
    elif case == "runtime":
        judge["python"] = {**judge["python"], "sha256": "0" * 64}
    elif case == "timeout":
        judge["timeout_s"] = 901
    elif case == "tree":
        judge["assignment_tree"] = delivered["tree"] = str(tree)
    elif case == "link":
        try:
            (tree / "alias").symlink_to(script)
        except OSError:
            pytest.skip("host cannot create symlinks")
    receipt = out / "delivery.json"
    receipt.write_text(json.dumps(record), encoding="utf-8")

    result = evaluate(receipt, **pin)
    if case in {"approved", "declared-only"}:
        assert result["status"] == "not-applicable"  # terminal; judge must still run
        assert next(q for q in result["questions"] if q["question"] == "judge")["outcome"] == "verified"
        assert marker.read_text() == ("11" if case == "approved" else "1")
    else:
        assert result["status"] == "could-not-run", result
        assert not marker.exists()
