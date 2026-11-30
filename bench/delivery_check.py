"""Re-derive the bytes, external judge, and retention basis of an ordinary CLI run.

Use only on trusted, stable CLI artifacts with an independently approved local judge.
Replay uses the local fixed driver and a fresh copy per shape; this is not a sandbox.
Exit codes: 0 verified, 1 contradicted, 2 could-not-run, 3 not-applicable (no retention).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.delivery_record import (  # noqa: E402
    CANDIDATE_TREES, ONLINE_RETENTION_BASIS, RECORD_KIND, RECORD_VERSION, REVIEW_TREE,
    manifest_sha256, online_pass_ids, tree_digest_of,
)
from bench.external_driver import (  # noqa: E402
    DRIVER, SHAPE_MODES, SHAPE_SOURCES, _oracle_invocation, python_receipt, run_shape, summarize,
)

from bench.review_comparison import COMPARISON_NAME, render_review_comparison  # noqa: E402

VERIFIED = "verified"
NOT_APPLICABLE = "not-applicable"
COULD_NOT_RUN = "could-not-run"
CONTRADICTED = "contradicted"
_EXIT = {VERIFIED: 0, CONTRADICTED: 1, COULD_NOT_RUN: 2, NOT_APPLICABLE: 3}
_MAX_TIMEOUT_S = 900
_MAX_TREE_ENTRIES = 10_000
_MAX_TREE_BYTES = 64 * 1024 * 1024


def _sha256(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _byte_receipt(value) -> bool:
    return (isinstance(value, dict) and value.keys() == {"size", "sha256"}
            and type(value["size"]) is int and value["size"] >= 0 and _sha256(value["sha256"]))


def _candidate_manifest(candidate) -> dict:
    manifest = candidate.get("tree_sha256_by_path")
    if not isinstance(manifest, dict) or not all(_byte_receipt(v) for v in manifest.values()):
        raise ValueError("candidate does not have a usable whole-tree manifest")
    return manifest


def _assignment(candidate, base: Path) -> tuple[Path, dict]:
    if not isinstance(candidate, dict) or candidate.get("tree") not in CANDIDATE_TREES.values():
        raise ValueError("candidate tree is not a supported CLI artifact location")
    return base / candidate["tree"], _candidate_manifest(candidate)


def _check_tree_input(root: Path) -> None:
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("recorded tree must be a real directory within the output")
    total = 0
    for count, path in enumerate(root.rglob("*"), 1):
        if count > _MAX_TREE_ENTRIES:
            raise ValueError("recorded tree exceeds replay entry limit")
        if path.is_symlink() or path.is_junction():
            raise ValueError("recorded tree contains a link or junction")
        if not path.is_dir():
            if not path.is_file():
                raise ValueError("recorded tree contains a non-regular file")
            total += path.stat().st_size
            if total > _MAX_TREE_BYTES:
                raise ValueError("recorded tree exceeds replay byte limit")


def _answer(question: str, outcome: str, why: str | None = None, **evidence) -> dict:
    return {"question": question, "outcome": outcome, "why": why, **evidence}


def _compare_bytes(root: Path, manifest: dict) -> dict:
    try:
        _check_tree_input(root)
        disk = tree_digest_of(root)
        if not all(_byte_receipt(v) for v in disk.values()):
            raise ValueError("not all disk bytes could be read")
    except (OSError, ValueError, RuntimeError) as exc:
        return _answer("bytes", COULD_NOT_RUN, str(exc))
    missing = sorted(manifest.keys() - disk.keys())
    extra = sorted(disk.keys() - manifest.keys())
    differing = sorted(p for p in manifest.keys() & disk.keys() if manifest[p] != disk[p])
    ok = not (missing or extra or differing)
    return _answer("bytes", VERIFIED if ok else CONTRADICTED,
                   None if ok else f"{len(differing)} differing, {len(missing)} missing, {len(extra)} extra",
                   files=len(disk), bytes=sum(v["size"] for v in disk.values()),
                   missing=missing, extra=extra, differing=differing)


def check_bytes(record: dict, base: Path, rebuilt_tree: Path | None = None) -> dict:
    try:
        root, manifest = _assignment(record.get("delivered"), base)
    except ValueError as exc:
        return _answer("bytes", COULD_NOT_RUN, str(exc))
    delivery = _compare_bytes(root, manifest)
    if rebuilt_tree is None:
        return delivery
    rebuilt = _compare_bytes(rebuilt_tree.absolute(), manifest)
    for status in (CONTRADICTED, COULD_NOT_RUN, VERIFIED):
        if delivery["outcome"] == status or rebuilt["outcome"] == status:
            break
    problems = [f"{label}: {answer['why']}"
                for label, answer in (("delivered tree", delivery), ("rebuilt tree", rebuilt))
                if answer["why"]]
    return _answer("bytes", status, "; ".join(problems) or None,
                   delivered=delivery, rebuilt=rebuilt)


def check_review_bytes(review, base: Path) -> dict:
    question = "review-bytes"
    try:
        if (not isinstance(review, dict) or review.get("tree") != REVIEW_TREE
                or review.get("status") != "review-only" or review.get("certified") is not False):
            raise ValueError("no usable review-only receipt")
        manifest = _candidate_manifest(review)
        online = review.get("online")
        if not isinstance(online, dict) or online.get("candidate_tree_sha256") != manifest_sha256(manifest):
            return _answer(question, CONTRADICTED, "manifest does not bind the observed candidate")
    except ValueError as exc:
        return _answer(question, COULD_NOT_RUN, str(exc))
    return {**_compare_bytes(base / REVIEW_TREE, manifest), "question": question,
            "scope": "byte identity only; not a certified repair"}


def check_review_comparison(record: dict, base: Path) -> dict:
    question = "review-compare"
    review = record["review_candidate"]
    if "comparison" not in review:
        return _answer(question, COULD_NOT_RUN, "run did not publish a comparison report")
    try:
        _, terminal = _assignment(record.get("delivered"), base)
        if record["delivered"]["tree"] != CANDIDATE_TREES["terminal"]:
            return _answer(question, CONTRADICTED, "comparison is not against the delivered terminal tree")
        expected, evidence = render_review_comparison(base)
        if (evidence != review["comparison"]
                or evidence["review_tree_sha256"] != manifest_sha256(_candidate_manifest(review))
                or evidence["terminal_tree_sha256"] != manifest_sha256(terminal)):
            return _answer(question, CONTRADICTED, "the current trees do not reproduce the recorded comparison")
        report = base / COMPARISON_NAME
        if not report.is_file() or report.is_symlink() or report.is_junction():
            return _answer(question, CONTRADICTED, "comparison report is missing or is not a regular file")
        with report.open("rb") as src:
            if src.read(len(expected) + 1) != expected:
                return _answer(question, CONTRADICTED, "saved report differs from the comparison of the current trees")
    except (OSError, ValueError, RuntimeError) as exc:
        return _answer(question, COULD_NOT_RUN, str(exc))
    return _answer(question, VERIFIED, scope="report matches current file bytes; not a certified repair")


def _judge_shape_evidence(judge) -> tuple[dict, list]:
    """Read the complete, typed set. This validates data, not execution authority."""
    if not isinstance(judge, dict):
        raise ValueError("no external judge receipt")
    mode = judge.get("shape_mode")
    if not isinstance(mode, str) or mode not in SHAPE_MODES or judge.get("shape_source") != SHAPE_SOURCES[mode]:
        raise ValueError("unsupported or inconsistent recorded judge shape mode")
    readings = judge.get("readings")
    if (not isinstance(readings, list) or not all(isinstance(r, dict) for r in readings)
            or tuple(r.get("shape") for r in readings) != SHAPE_MODES[mode]):
        raise ValueError(f"missing, misordered, or unexpected judge shape for {mode}")
    for row in readings:
        if row.get("ran") is not True:
            raise ValueError(f"{row['shape']}: original judge did not run ({row.get('why')})")
        if type(row.get("exit")) is not int or type(row.get("green")) is not bool:
            raise ValueError(f"{row['shape']}: no usable judge exit/verdict")
        streams = row.get("streams")
        if (not isinstance(streams, dict) or streams.keys() != {"stdout", "stderr"}
                or not all(_byte_receipt(item) for item in streams.values())):
            raise ValueError(f"{row['shape']}: no usable judge output digest")
        if not _sha256(row.get("assignment_sha256")):
            raise ValueError(f"{row['shape']}: no usable judge assignment digest")
    aggregate = judge.get("aggregate")
    if (not isinstance(aggregate, dict) or aggregate.keys() != summarize([]).keys()
            or not all(type(aggregate[k]) is bool for k in ("ran", "green", "shapes_disagree"))
            or not isinstance(aggregate["greens"], dict)
            or not all(type(ok) is bool for ok in aggregate["greens"].values())):
        raise ValueError("no usable aggregate external verdict")
    return aggregate, readings


def _approved_judge(base: Path, trusted_judge: Path | None, trusted_sha256: str | None) -> Path:
    if trusted_judge is None or not _sha256(trusted_sha256):
        raise ValueError("replay requires an independently approved local judge path and SHA-256")
    path = trusted_judge.resolve(strict=True)
    if not path.is_file() or path.is_relative_to(base) or path.stat().st_size > _MAX_TREE_BYTES:
        raise ValueError("approved judge must be a bounded regular file outside the output")
    if hashlib.sha256(path.read_bytes()).hexdigest() != trusted_sha256:
        raise ValueError("approved judge is no longer the frozen file")
    return path


def _replay_plan(candidate, base: Path, script: Path, trusted_sha256: str, timeout_cap: int):
    tree, manifest = _assignment(candidate, base)
    digest = manifest_sha256(manifest)
    judge = candidate.get("judge")
    aggregate, readings = _judge_shape_evidence(judge)
    if (judge.get("script") != str(script) or judge.get("script_sha256") != trusted_sha256
            or judge.get("driver") != DRIVER or judge.get("assignment_tree") != candidate["tree"]):
        raise ValueError("recorded judge identity, driver, or assignment is not allowed")
    runtime = judge.get("python")
    local = python_receipt()
    recorded_exe = runtime.get("executable") if isinstance(runtime, dict) else None
    if (not isinstance(recorded_exe, str) or not Path(recorded_exe).is_absolute()
            or runtime != {**local, "executable": recorded_exe}):
        raise ValueError("recorded Python identity does not match the local replay interpreter")
    timeout = judge.get("timeout_s")
    if not (type(timeout) is int and type(timeout_cap) is int
            and 1 <= timeout <= min(timeout_cap, _MAX_TIMEOUT_S)):
        raise ValueError("recorded judge timeout is outside the allowed range")
    for row in readings:
        shape = row["shape"]
        # The ephemeral paths are evidence only. Check the observed recipe, never access
        # these paths or pass recorded argv (including neutral -c text) to a process.
        if not all(isinstance(row.get(k), str) for k in ("tree_arg", "cwd")):
            raise ValueError(f"{shape}: missing original judge working directory or tree arg")
        arg, cwd = Path(row["tree_arg"]), Path(row["cwd"])
        if (not arg.is_absolute() or not cwd.is_absolute() or arg.name != "tree"
                or not re.fullmatch(r"app_[0-9a-f]{8}", arg.parent.name)
                or not re.fullmatch(r"run_[0-9a-f]{8}", cwd.name)
                or not cwd.parent.name.startswith("oracle-caller-") or cwd.parent != arg.parent.parent
                or row.get("argv") != [recorded_exe, *_oracle_invocation(script, arg, shape)[1:]]):
            raise ValueError(f"{shape}: recorded judge invocation is not allowed")
    _check_tree_input(tree)
    return tree, digest, timeout, aggregate, readings


def _replay_candidate(script: Path, plan: tuple, scratch: Path) -> dict:
    tree, digest, timeout, aggregate, readings = plan
    if any(row["assignment_sha256"] != digest for row in readings):
        return {"outcome": CONTRADICTED, "why": "recorded judge assignment differs from the candidate manifest"}
    observed = [run_shape(script, tree, timeout, row["shape"], scratch, expected_manifest=digest)
                for row in readings]
    checks = []
    for old, new in zip(readings, observed, strict=True):
        evidence = {k: new.get(k) for k in ("shape", "argv", "exit", "green", "streams")}
        if not new["ran"]:
            checks.append({**evidence, "outcome": COULD_NOT_RUN, "why": new["why"]})
        else:
            differing = [k for k in ("exit", "green", "streams") if new[k] != old[k]]
            checks.append({**evidence, "outcome": CONTRADICTED if differing else VERIFIED,
                           "why": ("replayed judge differs on " + ", ".join(differing)) if differing else None})
    actual = summarize(observed)
    problems = [f"{r['shape']}: {r['why']}" for r in checks if r["why"]]
    unable = any(r["outcome"] == COULD_NOT_RUN for r in checks)
    if not unable and aggregate != actual:
        problems.append("replayed aggregate differs from the recorded external verdict")
    return {"outcome": COULD_NOT_RUN if unable else CONTRADICTED if problems else VERIFIED,
            "why": "; ".join(problems) or None, "shapes": checks, "aggregate": actual}


def check_judge(record: dict, base: Path, timeout_cap: int = _MAX_TIMEOUT_S, *,
                trusted_judge: Path | None = None, trusted_sha256: str | None = None) -> dict:
    try:
        script = _approved_judge(base, trusted_judge, trusted_sha256)
        names = ["delivered"] + (["rejected"] if record.get("rejected") is not None else [])
        # Validate every recipe before launching any shape.
        plans = {name: _replay_plan(record.get(name), base, script, trusted_sha256, timeout_cap)
                 for name in names}
        with tempfile.TemporaryDirectory(prefix="oracle-caller-") as scratch:
            replayed = {name: _replay_candidate(script, plan, Path(scratch)) for name, plan in plans.items()}
    except (OSError, ValueError, RuntimeError) as exc:
        return _answer("judge", COULD_NOT_RUN, str(exc))
    outcomes = {result["outcome"] for result in replayed.values()}
    status = COULD_NOT_RUN if COULD_NOT_RUN in outcomes else CONTRADICTED if CONTRADICTED in outcomes else VERIFIED
    why = "; ".join(f"{name}: {v['why']}" for name, v in replayed.items() if v["why"])
    return _answer("judge", status, why or None, candidates=replayed)


def check_retention(record: dict) -> dict:
    selection, kept, refused = (record.get(k) for k in ("selection", "delivered", "rejected"))
    if not isinstance(selection, dict) or not isinstance(kept, dict):
        return _answer("retention", COULD_NOT_RUN, "selection or delivered candidate is missing")
    chosen = selection.get("chosen")
    if (not isinstance(chosen, str) or chosen not in CANDIDATE_TREES
            or type(selection.get("enabled")) is not bool):
        return _answer("retention", COULD_NOT_RUN, "selection has no usable decision")
    if kept.get("tree") not in CANDIDATE_TREES.values():
        return _answer("retention", COULD_NOT_RUN, "delivered candidate has no supported tree location")
    if kept.get("candidate") != chosen or kept.get("tree") != CANDIDATE_TREES[chosen]:
        return _answer("retention", CONTRADICTED, "delivered candidate conflicts with the recorded selection or tree")
    if chosen == "terminal":
        if refused is not None or selection.get("basis") is not None:
            return _answer("retention", CONTRADICTED, "terminal selection conflicts with a retention claim")
        return _answer("retention", NOT_APPLICABLE, "no earlier candidate was kept over the terminal one")
    if not isinstance(refused, dict):
        return _answer("retention", COULD_NOT_RUN, "no rejected candidate receipt")
    basis = selection.get("basis")
    if (not selection["enabled"] or basis not in ("external-green-over-terminal-red", ONLINE_RETENTION_BASIS)
            or refused.get("candidate") != "terminal" or refused.get("tree") != CANDIDATE_TREES["terminal"]
            or refused.get("tree_sha256_by_path") == kept.get("tree_sha256_by_path")):
        return _answer("retention", CONTRADICTED, "selection does not describe two distinct candidates with the retention rule enabled")
    try:
        results = []
        for candidate, expect_green in ((kept, True), (refused, False)):
            judge = candidate.get("judge")
            aggregate, rows = _judge_shape_evidence(judge)
            reading = candidate.get("reading")
            if (not isinstance(reading, dict) or not isinstance(reading.get("verdict"), str)
                    or any(type(reading.get(k)) is not bool for k in ("eligible", "tree_intact", "frozen_gate_green"))):
                raise ValueError("candidate missing selection-time verdict evidence")
            if (judge.get("assignment_tree") != candidate["tree"] or aggregate != summarize(rows)
                    or any(r["green"] != (r["exit"] == 0) for r in rows)
                    or aggregate["green"] != expect_green or aggregate["shapes_disagree"]
                    or reading["eligible"] != expect_green
                    or not (reading["tree_intact"] and reading["frozen_gate_green"])
                    or not reading["verdict"].startswith("SUCCESS (" if expect_green else "NOT SUCCESS (")):
                return _answer("retention", CONTRADICTED,
                               f"{candidate['candidate']}: readings do not support the stated retention decision")
            results.append(aggregate)
        shared = ("script", "script_sha256", "driver", "python", "shape_mode", "shape_source", "timeout_s")
        if any(kept["judge"].get(k) != refused["judge"].get(k) for k in shared):
            return _answer("retention", CONTRADICTED, "candidates did not use the same judge recipe")
    except ValueError as exc:
        return _answer("retention", COULD_NOT_RUN, str(exc))
    if basis != ONLINE_RETENTION_BASIS:
        if "online" in selection:
            return _answer("retention", CONTRADICTED, "online evidence conflicts with the stated retention rule")
        # Older v2 receipts certify the retrospective comparison only.
        return _answer("retention", VERIFIED, kept=results[0], refused=results[1], basis=basis)

    proof = selection.get("online")
    if not isinstance(proof, dict):
        return _answer("retention", COULD_NOT_RUN, "missing on-run own-test observation")
    path, attempt = proof.get("test_path"), proof.get("attempt")
    revision = kept.get("revision")
    manifest = kept.get("tree_sha256_by_path")
    if (not isinstance(path, str) or not path or not _byte_receipt(proof.get("test_bytes"))
            or type(attempt) is not int or attempt < 0 or not isinstance(revision, dict)
            or type(revision.get("attempt")) is not int or revision["attempt"] != attempt
            or not isinstance(manifest, dict)
            or proof.get("candidate_tree_sha256") != manifest_sha256(manifest)):
        return _answer("retention", CONTRADICTED, "the on-run observation does not bind the kept revision")
    passes = online_pass_ids(path, proof.get("baseline"), proof.get("early"))
    if not passes or passes != proof.get("passing_ids"):
        return _answer("retention", CONTRADICTED, "no matching own-test case failed on pristine and passed early")
    return _answer("retention", VERIFIED, kept=results[0], refused=results[1], basis=basis,
                   scope="on-run own-test evidence and independent early/terminal comparison",
                   passing_ids=passes, attempt=attempt)


def _legacy_questions(record, base: Path, case: str, early_grade: Path | None,
                      terminal_grade: Path | None, judge_record: Path | None, timeout_cap: int,
                      trusted_judge: Path | None, trusted_sha256: str | None) -> list[dict]:
    from bench import delivery_legacy as legacy

    byte_result = legacy.check_bytes(record, base, case, early_grade, terminal_grade)
    try:
        if judge_record is None:
            raise ValueError("no separate saved fixed-driver receipt bound to both revisions; historical argv/cwd are data only")
        pair, pair_base = legacy.bind_fixed_driver_receipt(judge_record, byte_result)
        if trusted_judge is not None:
            local = trusted_judge.resolve(strict=True)
            archive_roots = (base, *(p.resolve(strict=True) for p in (early_grade, terminal_grade) if p is not None))
            if any(local.is_relative_to(root) for root in archive_roots):
                raise ValueError("a legacy archive attachment cannot be the approved local judge")
        judge = check_judge(pair, pair_base, timeout_cap, trusted_judge=trusted_judge,
                            trusted_sha256=trusted_sha256)
        judge["scope"] = "separate fixed-driver run on matching visible bytes, not the archived external process"
        if judge["outcome"] == COULD_NOT_RUN:
            judge["why"] = f"unknown: {judge['why']}"
    except (OSError, ValueError, RuntimeError) as exc:
        outcome = CONTRADICTED if isinstance(exc, legacy.Conflict) else COULD_NOT_RUN
        judge = _answer("judge", outcome, str(exc) if outcome == CONTRADICTED else f"unknown: {exc}")
    return [byte_result, judge, legacy.check_retention()]


def evaluate(record_path: Path, timeout_cap: int = _MAX_TIMEOUT_S, *,
             trusted_judge: Path | None = None, trusted_sha256: str | None = None,
             rebuilt_tree: Path | None = None,
             legacy_case: str | None = None, legacy_early_grade: Path | None = None,
             legacy_terminal_grade: Path | None = None, legacy_judge_record: Path | None = None) -> dict:
    try:
        base = Path(record_path).resolve(strict=True).parent
        record = json.loads(Path(record_path).read_text(encoding="utf-8"))
        if legacy_case is not None:
            questions = _legacy_questions(record, base, legacy_case, legacy_early_grade,
                                          legacy_terminal_grade, legacy_judge_record, timeout_cap,
                                          trusted_judge, trusted_sha256)
        elif (not isinstance(record, dict) or record.get("kind") != RECORD_KIND
              or type(record.get("version")) is not int or record["version"] != RECORD_VERSION):
            raise ValueError("unsupported delivery record kind or version")
    except (OSError, ValueError, RuntimeError) as exc:
        return {"status": COULD_NOT_RUN, "record": str(record_path), "questions": [], "problems": [str(exc)]}
    if legacy_case is None:
        byte_result = check_bytes(record, base, rebuilt_tree)
        judge = check_judge(record, base, timeout_cap, trusted_judge=trusted_judge,
                            trusted_sha256=trusted_sha256)
        retention = check_retention(record)
        if retention.get("basis") == ONLINE_RETENTION_BASIS and retention["outcome"] == VERIFIED:
            for dependency in (byte_result.get("delivered", byte_result), judge):
                if dependency["outcome"] != VERIFIED:
                    retention = _answer("retention", dependency["outcome"],
                                        f"the {dependency['question']} question was not verified; no retention gain certified")
                    break
        questions = [byte_result, judge, retention]
        if "review_candidate" in record:
            review = record["review_candidate"]
            questions.append(check_review_bytes(review, base))
            if isinstance(review, dict) and ("comparison" in review or "comparison_problem" in review):
                questions.append(check_review_comparison(record, base))
    outcomes = {q["outcome"] for q in questions}
    # A confirmed contradiction stays red even if, for example, tampered bytes
    # also make safe replay impossible. Neither form of failure can become N/A.
    status = next(s for s in (CONTRADICTED, COULD_NOT_RUN, NOT_APPLICABLE, VERIFIED) if s in outcomes)
    return {"status": status, "record": str(record_path), "questions": questions,
            "problems": [q["why"] for q in questions if q["why"] and q["outcome"] != NOT_APPLICABLE]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--record", type=Path, required=True, help="path to delivery.json")
    parser.add_argument("--report", type=Path, help="also write the full JSON verdict here")
    parser.add_argument("--rebuilt-tree", type=Path, metavar="DIR",
                        help="also check an already rebuilt copy byte-for-byte; never applies a patch")
    parser.add_argument("--timeout-cap", type=int, default=_MAX_TIMEOUT_S,
                        help="refuse recorded timeouts above this limit (s; hard cap 900)")
    parser.add_argument("--trusted-judge", type=Path,
                        help="independently approved local judge; replay only trusted run artifacts")
    parser.add_argument("--trusted-judge-sha256",
                        help="independently pinned SHA-256 of the judge; do not take it from the record")
    parser.add_argument("--legacy-case", metavar="CASE",
                        help="opt into the November 19 history view, comparing its first and last checkpoints")
    parser.add_argument("--legacy-early-grade", type=Path, metavar="DIR",
                        help="cross-check the first checkpoint against a separate frozen candidate grading arm")
    parser.add_argument("--legacy-terminal-grade", type=Path, metavar="DIR",
                        help="cross-check the last checkpoint against a separate frozen candidate grading arm")
    parser.add_argument("--legacy-judge-record", type=Path, metavar="PATH",
                        help="separate existing fixed-driver v2 pair with matching visible source; not an execution grant")
    args = parser.parse_args(argv)
    if args.legacy_case is None and any((args.legacy_early_grade, args.legacy_terminal_grade, args.legacy_judge_record)):
        parser.error("legacy evidence options require --legacy-case")
    if args.legacy_case is not None and args.rebuilt_tree is not None:
        parser.error("--rebuilt-tree requires a whole-tree v2 record, not a legacy index")
    result = evaluate(args.record, args.timeout_cap, trusted_judge=args.trusted_judge,
                      rebuilt_tree=args.rebuilt_tree,
                      trusted_sha256=args.trusted_judge_sha256, legacy_case=args.legacy_case,
                      legacy_early_grade=args.legacy_early_grade, legacy_terminal_grade=args.legacy_terminal_grade,
                      legacy_judge_record=args.legacy_judge_record)
    if args.report:
        args.report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(result["status"].upper())
    for q in result["questions"]:
        print(f"  [{q['question']}] {q['outcome']}" + (f" ({q['scope']})" if q.get("scope") else "")
              + (f": {q['why']}" if q["why"] else ""))
    if not result["questions"]:
        for problem in result["problems"]:
            print(f"  [record] {problem}")
    return _EXIT[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
