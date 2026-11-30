"""#1329: a tree a model reads back must hold the BYTES that were written to it.

The defect this pins: every work-tree write used ``Path.write_text``, which opens in text
mode and, on Windows, rewrites each ``"\\n"`` as ``"\\r\\n"``. A 291-byte source was on disk
as 304 bytes (``8171a419e76354d8`` -> ``10c6b16accbb1576``), so the model was editing a tree
that does not exist on the delivery side. Three physical files were measured (#1318):
H1 ``cart/cart.py`` 291 -> 304, H1 ``tests/test_cart_selfcheck.py`` 365 -> 383, P1
``cart/cart.py`` 436 -> 455.

These tests assert the invariant, not a platform: on POSIX ``newline=""`` is a no-op and
they pass either way; on Windows they fail against ``write_text``.

Note the deliberate NON-claim: the read side (``read_text``) still normalises CRLF to LF.
That is an existing property and is NOT what this module covers.
"""
from __future__ import annotations

import hashlib

from harness.checks import CheckConfig, check_write
from harness.leaf import _erase_draft, _restore_deliverable_files, _write
from harness.staging import stage_blind, write_tree_file


def sha16(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


LF_SOURCE = '"""A minimal shopping cart."""\n\n\nclass Cart:\n    def __init__(self):\n        self.items = []\n'


def test_write_tree_file_is_byte_exact(tmp_path):
    target = tmp_path / "pkg" / "calc.py"
    written = write_tree_file(target, LF_SOURCE)
    assert target.read_bytes() == LF_SOURCE.encode("utf-8")
    assert written == LF_SOURCE.encode("utf-8")
    assert len(target.read_bytes()) == len(LF_SOURCE.encode("utf-8"))


def test_leaf_write_preserves_newlines(tmp_path):
    """The model's write path: what it typed is what lands (no CRLF inflation)."""
    target = _write(tmp_path, "cart/cart.py", LF_SOURCE)
    raw = target.read_bytes()
    assert raw == LF_SOURCE.encode("utf-8")
    assert b"\r\n" not in raw


def test_stage_blind_projection_is_byte_exact(tmp_path):
    stage_blind(tmp_path, {"cart/cart.py": LF_SOURCE,
                           "README.md": "# demo\n",
                           "tests/test_x.py": "def test_x():\n    assert True\n"})
    for rel in ("cart/cart.py", "README.md"):
        assert (tmp_path / rel).read_bytes() == {
            "cart/cart.py": LF_SOURCE, "README.md": "# demo\n"}[rel].encode("utf-8")
    # withheld test path never lands
    assert not (tmp_path / "tests" / "test_x.py").exists()


def test_erase_draft_and_restore_are_byte_exact(tmp_path):
    """Restoring a recorded revision must put back the same bytes it snapshotted."""
    (tmp_path / "pkg").mkdir()
    original = "def result():\n    return 41\n"
    path = tmp_path / "pkg" / "calc.py"
    write_tree_file(path, "def result():\n    return 42\n")
    _erase_draft(tmp_path, {"pkg/calc.py": original})
    assert path.read_bytes() == original.encode("utf-8")
    # a created draft is REMOVED, not written empty
    _erase_draft(tmp_path, {"pkg/new.py": None})
    assert not (tmp_path / "pkg" / "new.py").exists()
    _restore_deliverable_files(tmp_path, {"pkg/calc.py": original})
    assert path.read_bytes() == original.encode("utf-8")


def test_check_write_returns_the_bytes_it_landed(tmp_path):
    """The check pipeline's write reports the disk bytes, so a delta measures the disk."""
    import asyncio

    result = asyncio.run(check_write(tmp_path, "pkg/calc.py", LF_SOURCE, intent="source",
                                     config=CheckConfig(stages=())))
    assert result.ok
    raw = (tmp_path / "pkg" / "calc.py").read_bytes()
    assert raw == LF_SOURCE.encode("utf-8")
    assert sha16(raw) == sha16(LF_SOURCE.encode("utf-8"))
