"""Write the ordinary CLI's byte and external-judge audit record beside run.json."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from harness.staging import cache_artifact

RECORD_NAME = "delivery.json"
RECORD_KIND = "helpagent-delivery-record"
RECORD_VERSION = 2
CANDIDATE_TREES = {"terminal": "grade/repo", "retained": "grade/retained"}
REVIEW_TREE = "grade/review"  # Never an assignment for delivery or judge replay.
ONLINE_RETENTION_BASIS = "online-own-test-and-external-green-over-terminal-red"


def byte_evidence(raw: bytes) -> dict:
    return {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def own_test_observation(gate) -> dict:
    """The relevant fields of an already-observed kernel report, not a new read."""
    names = ("observed", "provenance", "process_exit", "anomaly", "n_tests",
             "n_failed", "n_errors", "passed_ids", "failed_ids", "expected_files")
    return {name: list(value) if isinstance(value := getattr(gate, name), tuple) else value
            for name in names}


def online_pass_ids(path: str, baseline: dict, candidate: dict) -> list[str]:
    """Find an unchanged own-test case that failed on pristine and passed early.

    A partial pass can authorize saving for inspection, not a claim. Setup errors,
    absent reports, canary-only passes and exit-status-only reads authorize nothing.
    """
    for observation in (baseline, candidate):
        if not isinstance(observation, dict):
            return []
        passed, failed, expected = (observation.get(key) for key in
                                    ("passed_ids", "failed_ids", "expected_files"))
        if not all(isinstance(items, list) and all(isinstance(item, str) for item in items)
                   for items in (passed, failed, expected)):
            return []
        count, failures, errors, exit_code = (observation.get(key) for key in
            ("n_tests", "n_failed", "n_errors", "process_exit"))
        if (observation.get("observed") is not True or observation.get("provenance") != "kernel"
                or any(type(i) is not int for i in (count, failures, errors, exit_code))
                or path not in expected or errors != 0 or count < len(passed) + len(failed)
                or count <= 0 or failures != len(failed) or set(passed) & set(failed)
                or exit_code != (1 if failures else 0)
                or observation.get("anomaly") != ("tests-failed" if failures else "")):
            return []
    return sorted(node for node in (set(baseline["failed_ids"]) & set(candidate["passed_ids"]))
                  if node.startswith(path + "::"))



def tree_digest_of(root: Path) -> dict:
    """Size and SHA-256 of each deliverable file, omitting only product cache artifacts."""
    out = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if cache_artifact(rel) or not path.is_file():
            continue
        try:
            raw = path.read_bytes()
        except OSError as exc:
            out[rel] = {"size": None, "sha256": f"unreadable:{type(exc).__name__}"}
        else:
            out[rel] = {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    return out


def manifest_sha256(manifest: dict) -> str:
    """SHA-256 of sorted, compact, ASCII-escaped JSON (no trailing newline)."""
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def external_evidence(external: dict, tree: str) -> dict | None:
    """Copy emission-time evidence; never reconstruct a command or reread judge bytes."""
    if not external.get("check"):
        return None
    return {"script": external["check"], "script_sha256": external.get("check_sha256"),
            "driver": external.get("driver"), "python": external.get("python"),
            "timeout_s": external.get("timeout_s"),
            "shape_mode": external.get("shape_mode"), "shape_source": external.get("shapes_source"),
            "assignment_tree": tree,
            "aggregate": {key: external.get(key) for key in
                          ("ran", "green", "greens", "shapes_disagree", "deciding_shape")},
            "readings": [{k: v for k, v in r.items() if k != "stdout_tail"}
                         for r in external.get("readings", [])],
            "why": external.get("why")}


def write_delivery_record(out_dir: Path, **fields) -> Path:
    record = {"kind": RECORD_KIND, "version": RECORD_VERSION, **fields}
    path = out_dir / RECORD_NAME
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return path
