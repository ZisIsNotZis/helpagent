"""The delivered file must be the candidate's bytes, not the platform's idea of them.

#1184 measured the defect on this checkout: `apply_produced` wrote with `Path.write_text`,
which on Windows opens in text mode and rewrites every "\\n" as "\\r\\n". A 291-byte
delivered `cart.py` (sha256[:16] `8171a419e76354d8`) landed as 304 bytes
(`10c6b16accbb1576`) while the run still reported SUCCESS. The grader had judged a tree
holding bytes the candidate never wrote, so `run.json`'s identity claim was false.

Both directions are pinned here because the second one is the trap a naive fix walks into:
a candidate that already uses CRLF must survive unchanged, not become "\\r\\r\\n".
"""
from __future__ import annotations

import shutil
from pathlib import Path

from bench.run_task import apply_produced


def _copy(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(Path(__file__).resolve().parents[2] / "bench" / "corpus"
                    / "T-16-class-state-leak" / "repo", root / "repo")
    return root / "repo"


def test_lf_candidate_lands_byte_identical(tmp_path: Path):
    copy = _copy(tmp_path)
    body = b'"""A minimal shopping cart."""\n\n\nclass Cart:\n    pass\n'
    applied, skipped = apply_produced(copy, {"cart/cart.py": body.decode("utf-8")})
    assert applied == ["cart/cart.py"] and not skipped
    assert (copy / "cart" / "cart.py").read_bytes() == body


def test_crlf_candidate_is_not_double_translated(tmp_path: Path):
    copy = _copy(tmp_path)
    body = b'"""A minimal shopping cart."""\r\n\r\n\r\nclass Cart:\r\n    pass\r\n'
    applied, _ = apply_produced(copy, {"cart/cart.py": body.decode("utf-8")})
    assert applied == ["cart/cart.py"]
    assert (copy / "cart" / "cart.py").read_bytes() == body


def test_grader_owned_paths_are_still_skipped(tmp_path: Path):
    copy = _copy(tmp_path)
    applied, skipped = apply_produced(copy, {"tests/test_cart.py": "# rewritten\n"})
    assert applied == []
    assert skipped == {"tests/test_cart.py": "grader-owned (test path or test infrastructure)"}
