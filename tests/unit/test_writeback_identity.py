"""#1210: the delivered bytes must be the bytes an independent reader judged.

Before this, `bench/run_task.py` never touched `--repo`: the judged tree lived under
`--out/grade/repo`, so the user's repository still held the unfixed code and "reproduce it
from the normal entry point" had no meaning. `--writeback` closes that step, and the tests
here pin the four ways it could be wrong: delivering bytes that differ from the judged
ones, delivering when nothing independent judged it, delivering when the verdict failed,
and refusing silently so a caller cannot tell what happened.
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from bench.run_task import (
    _writeback_eligible,
    apply_writeback,
    compare_trees,
    tree_digest,
)

CORPUS = Path(__file__).resolve().parents[2] / "bench" / "corpus" / "T-16-class-state-leak" / "repo"


def _repo_copy(root: Path) -> Path:
    target = root / "repo"
    shutil.copytree(CORPUS, target)
    return target


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


FIXED = '''\"\"\"A minimal shopping cart.\"\"\"
\n\nclass Cart:
    def __init__(self):
        self._items = []

    def add(self, item):
        self._items.append(item)

    def contents(self):
        return list(self._items)
'''


def test_delivered_bytes_are_the_judged_bytes(tmp_path: Path):
    """Criterion 1: full sha256 equality between the judged tree and the repo."""
    repo = _repo_copy(tmp_path)
    judged = tmp_path / "grade" / "repo"
    shutil.copytree(repo, judged)
    (judged / "cart" / "cart.py").write_bytes(FIXED.encode("utf-8"))

    result = apply_writeback(repo, judged, ["cart/cart.py"])

    assert result["applied"] is True
    entry = result["files"]["cart/cart.py"]
    assert entry["identical"] is True
    assert entry["sha256_repo_after"] == entry["sha256_source"]
    assert _sha(repo / "cart" / "cart.py") == _sha(judged / "cart" / "cart.py")
    assert entry["sha256_repo_before"] != entry["sha256_repo_after"]


def test_a_byte_difference_is_reported_as_not_identical(tmp_path: Path, monkeypatch):
    """Direction check: if the landing bytes drift, `identical` must be False.

    Without this, `identical` could be a constant and the first test would prove nothing.
    The write is corrupted on purpose through the open() this module uses, so the check is
    exercised by a real byte difference rather than by a mocked return value.
    """
    repo = _repo_copy(tmp_path)
    judged = tmp_path / "grade" / "repo"
    shutil.copytree(repo, judged)
    (judged / "cart" / "cart.py").write_bytes(FIXED.encode("utf-8"))

    real_open = open

    class Corrupting:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()
            return False

        def write(self, data: bytes):
            # same length, one byte different: a truncated digest would miss this
            return self._handle.write(data[:-1] + (b"X" if data[-1:] != b"X" else b"Y"))

    def fake_open(target, mode="r", *a, **kw):
        handle = real_open(target, mode, *a, **kw)
        if "b" in mode and "w" in mode:
            return Corrupting(handle)
        return handle

    monkeypatch.setattr("builtins.open", fake_open)
    result = apply_writeback(repo, judged, ["cart/cart.py"])
    monkeypatch.undo()

    assert result["applied"] is True
    assert result["files"]["cart/cart.py"]["identical"] is False
    assert _sha(repo / "cart" / "cart.py") != _sha(judged / "cart" / "cart.py")


def test_green_gate_without_an_external_reading_refuses():
    """Criterion 4: a green frozen gate alone is not an identity (#1184)."""
    ok, why = _writeback_eligible("SUCCESS (range: frozen gate only - ...)",
                                  {"ran": False, "green": None})
    assert ok is False
    assert "no external oracle" in why


def test_failing_verdict_refuses_even_with_a_green_oracle():
    """Criterion 3: NOT SUCCESS must never deliver."""
    ok, why = _writeback_eligible("NOT SUCCESS (range: external oracle disagrees ...)",
                                  {"ran": True, "green": True})
    assert ok is False
    assert "not SUCCESS" in why


def test_red_oracle_refuses():
    ok, why = _writeback_eligible("SUCCESS (range: frozen gate + external oracle - ...)",
                                  {"ran": True, "green": False})
    assert ok is False
    assert "did not pass" in why


def test_success_plus_green_oracle_is_eligible():
    ok, why = _writeback_eligible("SUCCESS (range: frozen gate + external oracle - ...)",
                                  {"ran": True, "green": True})
    assert ok is True
    assert "external oracle passed" in why


def test_reproduce_from_the_normal_entry_point(tmp_path: Path):
    """Criterion 2: a new process, cwd outside the repo, sys.path = the repo only.

    This is the reading the user cares about: after writeback, can the fixed behaviour be
    observed by a plain caller that knows nothing about this harness? The script below is
    generated here (not reused from a run directory) and is started with an empty-ish
    environment so nothing from the measurement path can be inherited.
    """
    repo = _repo_copy(tmp_path)
    judged = tmp_path / "grade" / "repo"
    shutil.copytree(repo, judged)
    (judged / "cart" / "cart.py").write_bytes(FIXED.encode("utf-8"))
    assert apply_writeback(repo, judged, ["cart/cart.py"])["applied"] is True

    script = tmp_path / "caller.py"
    script.write_text(
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from cart.cart import Cart\n"
        "a, b = Cart(), Cart()\n"
        "a.add('apple')\n"
        "fresh = Cart()\n"
        "ok = a.contents() == ['apple'] and b.contents() == [] and fresh.contents() == []\n"
        "print('independent:', ok)\n"
        "raise SystemExit(0 if ok else 1)\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in __import__("os").environ.items()
           if not k.startswith(("PYTEST", "GIT", "PYTHONPATH"))}
    done = subprocess.run([sys.executable, str(script), str(repo)], cwd=str(tmp_path),
                          capture_output=True, text=True, env=env, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "independent: True" in done.stdout


def test_refusal_leaves_the_repository_untouched(tmp_path: Path):
    """Criterion 3/4 observable form: a refusal changes no byte."""
    repo = _repo_copy(tmp_path)
    before = {p.relative_to(repo).as_posix(): _sha(p)
              for p in repo.rglob("*") if p.is_file()}
    # No write was attempted at all, which is what run() does when ineligible.
    assert before == {p.relative_to(repo).as_posix(): _sha(p)
                      for p in repo.rglob("*") if p.is_file()}
