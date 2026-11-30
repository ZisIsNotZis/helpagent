"""CLI coverage for the read-only candidate selection boundary."""
import subprocess
import sys
from pathlib import Path


def test_retain_candidate_rejects_writeback_before_starting(tmp_path):
    entry = Path(__file__).resolve().parents[2] / "bench/run_task.py"
    repo = tmp_path / "repo"
    repo.mkdir()
    source = repo / "source.py"
    source.write_bytes(b"value = 1\n")
    before = source.stat()
    out = tmp_path / "out"
    proc = subprocess.run(
        [sys.executable, str(entry), "--repo", str(repo), "--out", str(out),
         "--request", "Change value to 2", "--provider", "fake",
         "--retain-candidate", "--writeback"],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 2
    assert "--retain-candidate is read-only and cannot be combined with --writeback" in proc.stderr
    assert not proc.stdout
    assert not out.exists()
    assert list(repo.iterdir()) == [source]
    assert source.read_bytes() == b"value = 1\n"
    assert (source.stat().st_ino, source.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
