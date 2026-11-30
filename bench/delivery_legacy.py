"""Data-only adapter for the November 19 historical delivery projection.

No executor lives here. A separate saved fixed-driver receipt may be joined to
verified legacy revisions; historic argv/cwd, scripts, and verdicts are never used
as authority. The projection cannot certify selection or a delivered whole tree.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

from bench.delivery_record import CANDIDATE_TREES, RECORD_KIND, RECORD_VERSION
from bench.probes.retention_replay import tree_fingerprint

_PURPOSE = "delivery view: last visible revision, certifiable selection or explicit unverified, evidence gaps"
_AUTH = "none; caller-supplied offline fixture, authenticated=False throughout"
_LIMIT = 4 * 1024 * 1024
_MAX_FILES = 1000
_UNKNOWN = "could-not-run"
_BAD = "contradicted"
_OK = "verified"
_ERRORS = (OSError, ValueError, TypeError, KeyError, RuntimeError, binascii.Error)


class Conflict(ValueError):
    """Observed local evidence disagrees with the archived assertion."""


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _digest(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _path(value: str) -> str:
    rel = PurePosixPath(value)
    if (not value or rel.is_absolute() or rel.as_posix() != value or value == "."
            or "\\" in value or ":" in value or "\x00" in value or ".." in rel.parts):
        raise ValueError("noncanonical legacy path")
    return value


def _read(root: Path, relative: str) -> bytes:
    path = root / _path(relative)
    if (path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > _LIMIT):
        raise ValueError(f"not a bounded, regular legacy file: {relative}")
    return path.read_bytes()


def _object(raw: bytes) -> dict:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("expected a legacy object")
    return value


def _case(record, name: str) -> list[dict]:
    if (not isinstance(record, dict) or "kind" in record or "version" in record
            or record.get("purpose") != _PURPOSE or record.get("authentication") != _AUTH
            or not isinstance(record.get("cases"), list)):
        raise ValueError("unsupported delivery record kind or version")
    if not re.fullmatch(r"[a-z][a-z0-9]{0,31}", name):
        raise ValueError("invalid legacy case name")
    matches = [row for row in record["cases"] if isinstance(row, dict) and row.get("case") == name]
    if len(matches) != 1:
        raise ValueError("legacy case not uniquely present")
    match, = matches
    if not _digest(match.get("input_trajectory_sha256")):
        raise ValueError("missing legacy history identity")
    rows = match.get("checkpoints")
    if (not isinstance(rows, list) or not 2 <= len(rows) <= _MAX_FILES
            or any(not isinstance(r, dict) or type(r.get("cutoff")) is not int or r["cutoff"] < 0 for r in rows)
            or any(a["cutoff"] >= b["cutoff"] for a, b in zip(rows, rows[1:]))):
        raise ValueError("missing ordered legacy checkpoints")
    return rows


def _checkpoint(base: Path, name: str, row: dict) -> dict:
    cutoff = row["cutoff"]
    expected_name = f"{name}-cutoff-{cutoff}.json"
    view = row.get("last_retained_revision")
    if (row.get("decision_file") != expected_name or not _digest(row.get("decision_sha256"))
            or not isinstance(view, dict) or not _digest(view.get("implementation"))):
        raise ValueError("no usable legacy decision reference")
    raw = _read(base, f"replay/{expected_name}")
    if _sha(raw) != row["decision_sha256"]:
        raise Conflict("decision file SHA-256 mismatch")
    decision = _object(raw)
    retained = decision.get("retained")
    if decision.get("cutoff") != cutoff or not isinstance(retained, list) or len(retained) > _MAX_FILES:
        raise ValueError("no usable retained revisions in the decision")
    visible = [r for r in retained if isinstance(r, dict) and r.get("visibility") == "visible"
               and type(r.get("sequence")) is int and 0 <= r["sequence"] <= cutoff
               and _digest(r.get("implementation"))]
    if not visible:
        raise ValueError("no visible revision at the cutoff")
    selected = max(visible, key=lambda r: (r["sequence"], r["implementation"]))
    if any(selected.get(k) != view.get(k) for k in ("sequence", "implementation", "origin")):
        raise Conflict("checkpoint and decision disagree about the last visible revision")
    files = selected.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= _MAX_FILES:
        raise ValueError("no usable legacy visible file map")
    contents = {}
    for f in files:
        path = _path(f["path"])
        if path in contents or f.get("deleted") is not False or not _digest(f.get("sha256")):
            raise ValueError("legacy visible files must be distinct regular file payloads")
        content = base64.b64decode(f["bytes_base64"], validate=True)
        if _sha(content) != f["sha256"]:
            raise Conflict(f"checkpoint payload SHA-256 mismatch: {path}")
        contents[path] = content
    if tree_fingerprint(contents) != selected["implementation"]:
        raise Conflict("recomputed visible implementation fingerprint differs")
    return {"files": contents, "cutoff": cutoff, "implementation": selected["implementation"],
            "sequence": selected["sequence"], "decision_sha256": _sha(raw)}


def _byte_arm(base: Path, name: str, row: dict, grade_dir: Path | None) -> dict:
    try:
        revision = _checkpoint(base, name, row)
        files = revision.pop("files")
        proof = {**revision, "files": {p: {"size": len(raw), "sha256": _sha(raw)} for p, raw in files.items()}}
        if grade_dir is None:
            return {**proof, "outcome": _OK, "source": "archived checkpoint file payloads only"}
        grade = grade_dir.resolve(strict=True)
        meta = _object(_read(grade, "manifest.json"))
        target = _path(meta["target"])
        task = PureWindowsPath(meta["task"]).name
        if not re.fullmatch(r"T-[0-9]+-[A-Za-z0-9_-]+", task) or target not in files:
            raise ValueError("grade manifest does not identify a supported corpus task and target")
        work = grade / "work" / task
        candidate = _read(grade, "candidate.py")
        if candidate != files[target] or _sha(candidate) != meta.get("source_sha256"):
            raise Conflict(f"frozen candidate bytes differ from the checkpoint or manifest: {target}")
        for p, raw in files.items():
            if p != target and _read(work, f"repo/{p}") != raw:
                raise Conflict(f"retained work bytes differ from the checkpoint: {p}")
        return {**proof, "outcome": _OK, "source": "separate frozen candidate and visible work files"}
    except _ERRORS as exc:
        return {"outcome": _BAD if isinstance(exc, Conflict) else _UNKNOWN, "why": str(exc)}


def check_bytes(record, base: Path, case: str, early_grade: Path | None, terminal_grade: Path | None) -> dict:
    rows = _case(record, case)
    arms = {"early": _byte_arm(base, case, rows[0], early_grade),
            "terminal": _byte_arm(base, case, rows[-1], terminal_grade)}
    outcomes = {a["outcome"] for a in arms.values()}
    outcome = _BAD if _BAD in outcomes else _UNKNOWN if _UNKNOWN in outcomes else _OK
    why = "; ".join(f"{role}: {a['why']}" for role, a in arms.items() if a.get("why"))
    return {"question": "bytes", "outcome": outcome, "why": why or None, "candidates": arms,
            "scope": "visible source at the first and last checkpoints; original delivered tree unknown"}


def bind_fixed_driver_receipt(receipt: Path, byte_result: dict) -> tuple[dict, Path]:
    """Join a separate existing ordinary-CLI pair; never invent missing recipes.

    The existing judge checker still verifies the installed driver and the actual
    copied manifest before each execution. Extra files in the fixed-driver tree
    are not certified as original historical files.
    """
    if byte_result["outcome"] != _OK:
        raise ValueError("legacy revision bytes were not both verified")
    path = receipt.resolve(strict=True)
    pair = _object(_read(path.parent, path.name))
    if (pair.get("kind") != RECORD_KIND or type(pair.get("version")) is not int
            or pair["version"] != RECORD_VERSION):
        raise ValueError("not a saved ordinary-CLI fixed-driver receipt")
    for role, key, candidate in (("early", "delivered", "retained"), ("terminal", "rejected", "terminal")):
        arm = pair.get(key)
        if not isinstance(arm, dict) or arm.get("candidate") != candidate or arm.get("tree") != CANDIDATE_TREES[candidate]:
            raise ValueError(f"no fixed-driver {role} candidate receipt")
        files = byte_result["candidates"][role]["files"]
        manifest = arm.get("tree_sha256_by_path")
        if not isinstance(manifest, dict) or any(manifest.get(p) != proof for p, proof in files.items()):
            raise Conflict(f"fixed-driver {role} receipt does not bind the verified visible bytes")
    return pair, path.parent


def check_retention() -> dict:
    # The projection's status, asserted positives and product claims are not receipts.
    return {"question": "retention", "outcome": _UNKNOWN,
            "why": "unknown: no independent selection-time receipts or actual delivery binding in this legacy format",
            "facts": {"early_positive_at_selection": "unknown", "terminal_frozen_gate_green": "unknown",
                      "actual_retention_selection": "unknown"}}
