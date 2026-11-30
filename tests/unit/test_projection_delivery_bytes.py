"""The blind projection and the delivery must both be the repository's bytes.

#1184 fixed the delivery side (`bench.run_task.apply_produced`); #1209 found the same
defect on the harness-visible side: `harness.staging.stage_blind` wrote with `write_text`,
so on Windows the tree the model read had every `"\\n"` turned into `"\\r\\n"`. A 60-byte
source file (sha256[:16] `52ab9c1246edab8f`) was projected as 65 bytes
(`fa8d73c925ccd63f`), i.e. the run was reading files the repository does not contain.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from harness.staging import stage_blind

LF = b'"""A minimal shopping cart."""\n\n\nclass Cart:\n    items = []\n'


def _sha16(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def test_lf_source_is_projected_byte_identical(tmp_path: Path):
    # The snapshot step (`bench.run_task.read_repo`) hands stage_blind TEXT, exactly as the
    # product does; the bytes landing in the workdir must equal the file on disk.
    stage_blind(tmp_path, {"cart/cart.py": LF.decode("utf-8")})
    landed = (tmp_path / "cart" / "cart.py").read_bytes()
    assert landed == LF
    assert _sha16(landed) == "52ab9c1246edab8f"


def test_projection_does_not_invent_crlf(tmp_path: Path):
    stage_blind(tmp_path, {"cart/cart.py": LF.decode("utf-8")})
    landed = (tmp_path / "cart" / "cart.py").read_bytes()
    assert b"\r\n" not in landed


def test_withheld_paths_are_still_withheld(tmp_path: Path):
    withheld = stage_blind(tmp_path, {"cart/cart.py": LF.decode("utf-8"),
                                      "tests/test_cart.py": "def test_x(): pass\n"})
    assert withheld == ["tests/test_cart.py"]
    assert not (tmp_path / "tests").exists()
