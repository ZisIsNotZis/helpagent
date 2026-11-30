"""The normal CLI receipt must match both the leaf decision and landed bytes."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("refused", [True, False], ids=["refused", "delivered"])
def test_revision_receipt(tmp_path: Path, refused: bool):
    root = Path(__file__).resolve().parents[2]
    repo = tmp_path / "repo"
    out = tmp_path / "out"
    before = b"def result():\n    return 0\n"
    fixed = b"def result():\n    return 42\n"
    pristine = {
        "pkg/__init__.py": b"", "pkg/calc.py": before, "pkg/extra.py": b"x = 0\n",
        "tests/test_calc.py": b"from pkg.calc import result\n\ndef test_module_imports():\n    assert callable(result)\n",
    }
    for name, data in pristine.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def write(path, body):
        return {"status": "ok", "comment": "edit " + path, "file_path": path, "content": body}

    extra = write("pkg/extra.py", "marker = 1\n")
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"write_test": [
        write("tests/test_self.py", "from pkg.calc import result\n\ndef test_goal():\n    assert result() == 42\n"),
        write("pkg/calc.py", fixed.decode()),
        write("pkg/calc.py", fixed.decode() + "\n\ndef helper():\n    return 1\n"),
        extra, extra,
    ]}), encoding="utf-8")
    oracle = tmp_path / "oracle.py"
    oracle.write_text("import sys\nfrom pathlib import Path\n"
                      "data = (Path(sys.argv[1]) / 'pkg/calc.py').read_bytes()\n"
                      "sys.exit(0 if b'return 42' in data else 1)\n", encoding="utf-8")
    request = "Make pkg/calc.py return 42."
    if refused:
        request += " Also update pkg/extra.py so it records the revision that changed the result."
    env = {k: v for k, v in os.environ.items() if not k.startswith("HELPAGENT_RETENTION")}
    proc = subprocess.run([
        sys.executable, str(root / "bench/run_task.py"), "--repo", str(repo),
        "--request", request, "--provider", "fake", "--fake-script", str(script),
        "--external-check", str(oracle), "--out", str(out), "--writeback", "--calls", "24",
    ], cwd=root, env=env, capture_output=True, text=True, timeout=120)
    receipt_path = out / "run.json"
    assert receipt_path.is_file(), (proc.returncode, proc.stdout, proc.stderr)
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    events = [json.loads(line) for line in (out / "trajectory.jsonl").read_text(
        encoding="utf-8").splitlines()]
    refusals = [row["data"] for row in events if row.get("event") == "restore_refused"]
    selected = receipt["delivered_revision"]
    assert selected["restore_refused"] is refused
    actual = {p.relative_to(repo).as_posix(): p.read_bytes()
              for p in repo.rglob("*") if p.is_file()}
    if refused:
        assert proc.returncode == 1, proc.stdout
        assert len(refusals) == 1
        assert selected["restore_refused_reason"] == refusals[0]["reason"]
        assert selected["coverage_missing"] == refusals[0]["coverage_missing"]
        assert "pkg/extra.py" in selected["restore_refused_reason"]
        assert selected["no_change_delivery"] is True
        assert receipt["writeback"]["applied"] is False
        assert actual == pristine
    else:
        assert proc.returncode == 0, proc.stdout
        assert not refusals
        assert receipt["writeback"]["applied"] is True
        assert receipt["writeback"]["files"]["pkg/calc.py"]["sha256_source"] == hashlib.sha256(fixed).hexdigest()
        assert actual == {**pristine, "pkg/calc.py": fixed}
