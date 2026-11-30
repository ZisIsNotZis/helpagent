#!/usr/bin/env python
"""ONE command: a plain local Python repo + a task request -> a diff, a trajectory,
and an externally VERIFIED success level.

This is the standalone driver the project exists for. Given a repository (no corpus
layout, no ``checks.py``, no ``request.md`` required) and a task request, it:

1. snapshots the input repository (skipping interpreter/pytest cache artifacts),
2. stages the BLIND projection into an isolated work copy (:func:`stage_blind`), so the
   run never sees the repo's own tests or test infrastructure and never touches the
   original working tree,
3. runs the leaf loop with the chosen provider (``fake`` for a scripted, deterministic
   run; ``deepseek``/``llama`` for a real model),
4. restores any recorded write deviation, applies the delivered changes to the original
   snapshot and runs the repo's OWN tests there (the external gate), and
5. writes ``diff.patch``, ``trajectory.jsonl`` and ``run.json`` into ``--out``.

The exit status is the measurement, not the claim: a run that claims success but whose
repo tests do not pass is a FALSE SUCCESS and exits 1. A correct fix exits 0. That
negative control is the point of the driver.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import difflib
import dis
import hashlib
import json
import shutil
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bench.checks.boundary_probe import probe as boundary_probe  # noqa: E402
from bench.blind_run import (  # noqa: E402
    produced_files,
    quadrant,
    restore_deviations,
    verified_quadrant,
)
from bench.delivery_record import (  # noqa: E402
    ONLINE_RETENTION_BASIS, REVIEW_TREE, byte_evidence, external_evidence, manifest_sha256,
    online_pass_ids, own_test_observation, tree_digest_of, write_delivery_record,
)
from bench.external_driver import (  # noqa: E402
    DRIVER, SHAPE_MODES, SHAPE_SOURCES, _NEUTRAL_DRIVER, _oracle_invocation,
    python_receipt, run_shape as _run_external_shape, summarize,
)
from bench.external_score import (  # noqa: E402
    _corpus_test_files,
    _report_gate,
    external_score,
)
from bench.review_comparison import COMPARISON_NAME, render_review_comparison  # noqa: E402
from bench.v2_leaf import build_spec  # noqa: E402
from bench.probes.retention_replay import record_candidate_tree  # noqa: E402
from harness.budget import Budget, default_deadline  # noqa: E402
from harness.fake_model import FakeModelRunner  # noqa: E402
from harness.gate_report import GateReport  # noqa: E402
from harness.leaf import (VERIFICATION_MODES, run_leaf, _requirement_coverage,
                          _request_coverage, documented_api_problem)  # noqa: E402
from harness.staging import (  # noqa: E402
    TreeDecodeError,
    cache_artifact,
    is_test_path,
    owned_paths,
    pytest_isolation_env,
    read_tree_file,
    shadowing_path,
    stage_blind,
    write_tree_file,
)
from harness.telemetry import clear_sinks, jsonl_sink, set_sink  # noqa: E402
from harness.telemetry import record as trace  # noqa: E402

_IGNORE_PARTS = {".git", ".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache"}
_MAX_DIFF_BYTES = 400_000
_BASE_TEST_ENVIRONMENT = (
    "The tests must collect on the original code. Put imports for modules or symbols that "
    "the task asks you to add inside the tests that exercise those new names."
)
_WINDOWS_TEST_ENVIRONMENT = (
    "Own tests run on Windows. Changing Unix permission bits with chmod does not reliably "
    "make a read fail here. When checking how code handles a failed read or write, make that "
    "operation raise the relevant exception in a controlled test instead. If the task itself "
    "changes access control, use a test appropriate for the target platform."
)


def _posix(rel: str) -> str:
    """Repo-relative path spelling, always with forward slashes.

    ``produced_files`` builds its keys with ``str(path.relative_to(workdir))``, which on
    Windows yields backslashes. Every classifier in :mod:`harness.staging` (``owned_paths``,
    ``shadowing_path``) and every comparison against the pristine repo uses posix paths,
    so a backslash spelling would both mis-classify a test path and make every file look
    new. Normalise once, at the door.
    """
    return PurePosixPath(rel.replace(chr(92), "/")).as_posix()


def read_repo(repo: Path, problems: list | None = None) -> dict[str, str]:
    """Every deliverable file in ``repo`` (posix-relative path -> text).

    Cache artifacts (``.git``, ``__pycache__``, ``*.pyc``, ``.pytest_cache``) are the
    interpreter's and pytest's, never the run's, so they are never staged.

    #1706: through :func:`read_tree_file`, so the decoding is the inverse of the writer's
    ``utf-8`` instead of the host locale. A file this chain genuinely cannot carry is
    appended to ``problems`` as a named record; it is never dropped in silence, because a
    missing entry here reads downstream as "the candidate never wrote that file".
    """
    files: dict[str, str] = {}
    for path in sorted(repo.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(repo).as_posix()
        if cache_artifact(rel):
            continue
        try:
            files[rel] = read_tree_file(path, rel)
        except (TreeDecodeError, OSError) as exc:
            if problems is not None:
                problems.append({"path": rel, "why": str(exc) or type(exc).__name__})
            continue
    return files


def make_model(provider: str, server: str | None, script: Path | None):
    if provider == "fake":
        if script is None:
            raise SystemExit("--provider fake needs --fake-script <script.json>")
        return FakeModelRunner(json.loads(Path(script).read_text()))
    if provider == "llama":
        from harness.model import LlamaServerRunner

        return LlamaServerRunner(server or "http://127.0.0.1:8080")
    if provider == "deepseek":
        from harness.deepseek import DeepSeekRunner

        return DeepSeekRunner()
    raise SystemExit(f"unknown provider {provider!r}")


def git_status(repo: Path) -> tuple[bool, str]:
    """Whether ``repo`` is a git work tree and its porcelain status (best effort)."""
    try:
        proc = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--", "."],
                              capture_output=True, encoding="utf-8", errors="replace", timeout=120)
    except (OSError, subprocess.SubprocessError):
        return False, ""
    if proc.returncode != 0:
        return False, proc.stderr.strip()
    return True, proc.stdout


def pristine_copy(repo: Path, dest: Path) -> Path:
    shutil.copytree(repo, dest,
                    ignore=shutil.ignore_patterns(*_IGNORE_PARTS, "*.pyc", "*.pyo"),
                    dirs_exist_ok=False)
    return dest


def apply_produced(copy: Path, produced: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """Write the delivered files onto the pristine copy, refusing the grader surface.

    Test paths and test infrastructure belong to the grader, and a top-level module
    that could shadow an interpreter import must not land; both are recorded as skipped
    rather than applied.
    """
    applied: list[str] = []
    skipped: dict[str, str] = {}
    for rel, text in sorted(produced.items()):
        if owned_paths(rel):
            skipped[rel] = "grader-owned (test path or test infrastructure)"
            continue
        if shadowing_path(rel):
            skipped[rel] = "module-shadow (top-level name shadows an import)"
            continue
        # The candidate's own bytes, through the ONE writer (#1184 here, #1209 in
        # staging, #1329 in the leaf's work tree): `write_text` opens in text mode, which
        # on Windows rewrites every line break: #1184 measured a 291-byte delivered file
        # landing as 304 bytes with sha 10c6b16accbb1576 instead of 8171a419e76354d8. A
        # delivery whose bytes differ from the candidate's is not the thing the grader
        # judged, so the identity claim in run.json would be false.
        write_tree_file(copy / rel, text)
        applied.append(rel)
    return applied, skipped


def unified_diff(before: dict[str, str], after: dict[str, str]) -> str:
    def patch_lines(text):
        # Unified diff uses LF records; a bare CR or Unicode separator is file content.
        *complete, last = text.split("\n")
        return [line + "\n" for line in complete] + ([last] if last else [])

    chunks: list[str] = []
    for rel in sorted(set(before) | set(after)):
        old = before.get(rel, "")
        new = after.get(rel, "")
        if old == new:
            continue
        if len(old) + len(new) > _MAX_DIFF_BYTES:
            chunks.append(f"--- a/{rel}\n+++ b/{rel}\n(large file, diff omitted)\n")
            continue
        for line in difflib.unified_diff(
                patch_lines(old), patch_lines(new),
                fromfile=f"a/{rel}" if rel in before else "/dev/null",
                tofile=f"b/{rel}" if rel in after else "/dev/null"):
            chunks.append(line)
            if not line.endswith("\n"):
                chunks.append("\n\\ No newline at end of file\n")
    return "".join(chunks)



def _boundary_check(copy: Path, criteria: list[str], request: str, mode: str,
                    timeout: int) -> dict:
    """A cold, offline second opinion on the delivery, from the request's own words.

    This is supplied to the gate as a SEPARATE observation, never as a replacement for
    ``gate.green``: ``gate.green`` keeps meaning exactly "the repository's own frozen tests
    pass" (that is the ``6/6`` in real-1), while this sits beside it. When nothing is
    derivable the verdict says so instead of pretending the coverage is wider than it is.

    ``mode`` sets how much weight that reading carries. ``report`` (the default) only reports
    it: a derived assertion that fails is printed, but the verdict stays whatever the frozen
    gate earned - the probe holds no veto over a reading the request never stated. ``on``
    lets it take a verdict DOWN, and only for assertions the request states in words; even
    then it can never make a verdict up. ``off`` skips it entirely.

    ``copy`` is the pristine copy with the delivered changes applied - the same tree the
    frozen gate just judged - so both readings describe one delivery.
    """

    if mode == "off":
        return {"ran": False, "green": None, "applied": False, "enforces": False,
                "mode": mode, "why": "disabled with --boundary off"}
    text = chr(10).join(criteria) if criteria else request
    try:
        obs = boundary_probe(copy, text)
    except Exception as exc:  # noqa: BLE001 - a probe crash must not lose the whole run
        return {"ran": False, "green": None, "applied": False,
                "enforces": mode == "on", "mode": mode,
                "why": f"{type(exc).__name__}: {exc}"}
    return {
        "ran": bool(obs.get("ran")),
        "applied": bool(obs.get("ran")),
        "green": obs.get("green"),
        "enforces": mode == "on",
        "mode": mode,
        "derived": obs.get("derived", 0),
        "passed": list(obs.get("passed_ids") or []),
        "failed": dict(obs.get("failed_ids") or {}),
        "notes": list(obs.get("notes") or []),
        "criteria_source": "explicit" if criteria else "request",
        "why": obs.get("why"),
        "scope": "frozen repo tests only",
    }


#: The request phrases that state the backward-compatibility clause (#1452).
#:
#: Phrase matching, deliberately not a parser. A task whose request says none of these gets
#: ``not-applicable`` and no reading at all, so a clause the request never wrote can never
#: take a verdict down. This is the whole reason the reading is safe to add: the ONLY thing
#: it claims is "the request wrote this sentence", and the request text is the caller's.
_COMPAT_PHRASES = (
    "existing callers", "existing caller", "without the argument",
    "must keep working", "backwards compatible", "backward compatible",
)


def _compat_mode() -> str:
    """Whether the compatibility reading runs, and where that came from (#1452)."""
    if os.environ.get("HELPAGENT_CALL_COMPAT", "").strip().lower() == "off":
        return "HELPAGENT_CALL_COMPAT=off"
    return "default (set HELPAGENT_CALL_COMPAT=off for the #1355b behaviour)"


def _compat_clause(request: str) -> str | None:
    """The request's own words that make the compatibility clause binding, or None."""
    lowered = (request or "").lower()
    for phrase in _COMPAT_PHRASES:
        if phrase in lowered:
            return phrase
    return None


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict:
    """What a signature accepts, read statically: no call, no import, no execution."""
    args = node.args
    positional = [p.arg for p in list(args.posonlyargs) + list(args.args)]
    return {
        "positional": positional,
        "required_positional": len(positional) - len(args.defaults),
        "kwonly_required": [p.arg for p, d in zip(args.kwonlyargs, args.kw_defaults)
                            if d is None],
        "varargs": args.vararg is not None,
        "varkw": args.kwarg is not None,
        "line": node.lineno,
    }


def _top_level_functions(files: dict[str, str]) -> tuple[dict[str, dict], list[str]]:
    """``{rel: {qualified name: signature}}`` for the callable surface of every SOURCE file.

    The surface is what an existing caller can import and call: the module's top-level
    functions AND the methods of the module's top-level classes, the latter keyed
    ``Class.method``. #1463: #1452 read only ``tree.body`` functions, so moving
    ``sync_record`` onto ``Service`` made the old name disappear and the reading went
    GREEN - the same sentence broken, the door opened by a refactor rather than by an
    argument. A class method is part of the old call surface for exactly the same reason a
    top-level function is: an existing caller names it.

    Test paths and test infrastructure are excluded through ``owned_paths`` - the one
    definition of the grader's surface - so a reading of "the API that existed before"
    never counts a test helper as API.
    """
    surface: dict[str, dict] = {}
    notes: list[str] = []
    unreadable: list[dict] = []
    for rel, text in sorted(files.items()):
        if not rel.endswith(".py") or owned_paths(rel):
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            notes.append(f"{rel}: not parsable ({exc.msg}, line {exc.lineno}); not read")
            unreadable.append({"rel": rel, "why": f"{exc.msg} at line {exc.lineno}"})
            continue
        funcs: dict[str, dict] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funcs.setdefault(node.name, _signature(node))
            elif isinstance(node, ast.ClassDef):
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        funcs.setdefault(f"{node.name}.{sub.name}", _signature(sub))
        # #1463: a module-level alias is how a refactor keeps the old import working
        # (``sync_record = Service().sync_record``, or ``from .impl import sync_record``).
        # The old call shape survives SYNTACTICALLY even though no ``def`` sits there, so
        # treating the name as gone would be the false red this unit must not introduce.
        # Read as "the name is still bound here; its arguments are not statically
        # recoverable", which is the weaker, honest claim.
        for node in tree.body:
            targets: list[str] = []
            if isinstance(node, ast.Assign):
                targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target.id] if isinstance(node.target, ast.Name) else []
            elif isinstance(node, ast.ImportFrom):
                targets = [a.asname or a.name for a in node.names]
            for name in targets:
                funcs.setdefault(name, {"positional": None, "required_positional": None,
                                        "kwonly_required": None, "varargs": None,
                                        "varkw": None, "line": node.lineno,
                                        "alias": True})
        if funcs:
            surface[rel] = funcs
    return surface, notes, unreadable


def _is_private(qualified: str) -> bool:
    """True when no part of a qualified name is a promise to an existing caller."""
    return any(part.startswith("_") for part in qualified.split("."))


def _where_delivered(qualified: str, after: dict[str, dict]) -> list[dict]:
    """Every place in the delivered tree the same callable name still exists.

    A vanished name that reappears here was MOVED, not deleted - and a move is what breaks
    an existing caller: ``from api.service import sync_record`` keeps failing whether the
    function now lives on a class or in another module. Only names that reappeared nowhere
    can be a plain deletion, and even then only a private one is a fix's own business.
    """
    bare = qualified.rsplit(".", 1)[-1]
    found: list[dict] = []
    for rel, funcs in sorted(after.items()):
        for name in sorted(funcs):
            if funcs[name].get("alias"):
                # #1463: an ordinary ``from api.client import fetch`` in ANOTHER module binds
                # the same name and means nothing about a move - if this name had still been
                # bound in its own module the caller would not be missing it. Counting
                # imports here made a garbled neighbour file look like a relocation.
                continue
            if name == qualified:
                found.append({"rel": rel, "qualified": name, "kind": "module"})
            elif name.rsplit(".", 1)[-1] == bare:
                kind = "method" if "." in name else "module"
                found.append({"rel": rel, "qualified": name, "kind": kind})
    return found


def _call_compat_reading(pristine_files: dict[str, str], delivered_files: dict[str, str],
                         request: str) -> dict:
    """Does the delivery still accept every call shape the OLD signatures accepted?

    #1452: the request states, in words, "Existing callers without the argument must keep
    working". The frozen gate cannot see that sentence: `N1-required-timeout` (which makes
    `timeout` required) passes the repository's tests, the neutral reading, the parent
    reading and the corpus grader, and was DELIVERED (#1355b). The missing observation is
    not behavioural - it is the signature contract, and it is decidable statically.

    The witness is the pristine tree itself: for every top-level function of a source file,
    the minimal call the pristine signature allowed (all required positional arguments, no
    keyword arguments) must still bind against the delivered signature. Adding a defaulted
    parameter keeps that true; adding a REQUIRED one breaks it, which is exactly what the
    sentence forbids.

    What this does NOT claim, and the report must repeat: it is signature acceptance, not
    behavioural equivalence, and it is one clause from one sentence - not a general parser
    for requests. A function that disappeared is REPORTED, not judged, because a fix may
    legitimately remove a private helper.

    Nothing here runs the candidate: both arguments are source text already on disk, so the
    reading cannot be moved by anything the delivery prints.
    """
    mode = _compat_mode()
    if mode == "HELPAGENT_CALL_COMPAT=off":
        return {"ran": False, "status": "off", "source": mode, "clause": None,
                "why": "disabled with HELPAGENT_CALL_COMPAT=off"}
    clause = _compat_clause(request)
    if clause is None:
        return {"ran": False, "status": "not-applicable", "source": mode, "clause": None,
                "why": "the request states no backward-compatibility clause; nothing to read"}
    before, notes_before, _ = _top_level_functions(pristine_files)
    after, notes_after, unreadable = _top_level_functions(delivered_files)
    notes = notes_before + notes_after
    violations: list[dict] = []
    checked = 0
    for rel, funcs in sorted(before.items()):
        delivered_funcs = after.get(rel) or {}
        for name, old in sorted(funcs.items()):
            if old.get("alias"):
                # #1463: this name was already an alias in the pristine tree, so the reading
                # has no old argument list to hold the delivery to. Nothing to compare.
                continue
            new = delivered_funcs.get(name)
            if new is None and any(u["rel"] == rel for u in unreadable):
                # #1463: the file the old name lived in could not be parsed, so nothing is
                # known about that name. Saying "moved" or "vanished" here would report a
                # cause the reading never observed - the same defect as #1452's first
                # version, which called a legitimate API a missing surface. Named, not judged.
                notes.append(f"{rel}::{name} could not be judged: the delivered file is not "
                             f"parsable; the parse error is the finding, not this name")
                continue
            if new is None:
                # #1463: a name that vanished is not automatically a legal deletion. Three
                # outcomes, and only the last one is a fix's own business:
                #   - it reappeared as ``Class.method`` in this tree -> MOVED, so an existing
                #     caller's ``from ... import name`` still breaks. Red, named.
                #   - it reappeared somewhere else entirely -> moved across modules. Red too;
                #     the old import path is broken either way.
                #   - it is nowhere and it was private -> a legal deletion. Note only.
                if _is_private(name):
                    # No part of a private name is a promise to an existing caller, so a
                    # fix may delete it OR move it; #1452 already said the deletion is
                    # legal, and the same reasoning covers the move.
                    notes.append(f"{rel}::{name} is not defined at that name in the delivered "
                                 f"tree; it is private, so removing or relocating it is the "
                                 f"fix's own business (reported, not judged)")
                    continue
                landed = _where_delivered(name, after)
                if landed:
                    moved = landed[0]
                    violations.append({
                        "target": f"{rel}::{name}",
                        "kind": "moved",
                        "moved_to": f"{moved['rel']}::{moved['qualified']}",
                        "moved_kind": moved["kind"],
                        "missing_arguments": [],
                        "pristine_call": (f"{name}(" + ", ".join(
                            old["positional"][:old["required_positional"]]) + ")"),
                        "delivered_signature": "",
                        "delivered_line": after[moved["rel"]][moved["qualified"]]["line"],
                    })
                    continue
                violations.append({
                    "target": f"{rel}::{name}",
                    "kind": "vanished",
                    "moved_to": "",
                    "moved_kind": "",
                    "missing_arguments": [],
                    "pristine_call": (f"{name}(" + ", ".join(
                        old["positional"][:old["required_positional"]]) + ")"),
                    "delivered_signature": "",
                    "delivered_line": None,
                })
                continue
            if new.get("alias"):
                # #1463: the name is still bound at module level, but as an alias whose
                # arguments this reading cannot see. Counting it as checked would claim a
                # verification that did not happen; judging it red would punish the
                # refactor that kept the promise. Reported, not counted.
                notes.append(f"{rel}::{name} is bound in the delivered tree as an alias; "
                             f"its signature is not statically readable, so its arguments "
                             f"were not verified (reported, not judged)")
                continue
            checked += 1
            missing: list[str] = []
            # The old caller passed exactly the old required positional arguments.
            if new["required_positional"] > old["required_positional"]:
                missing += new["positional"][old["required_positional"]:
                                             new["required_positional"]]
            # A new keyword-only parameter with no default is just as unpassable.
            old_names = set(old["positional"]) | set(old["kwonly_required"])
            missing += [n for n in new["kwonly_required"] if n not in old_names]
            if not missing:
                continue
            violations.append({
                "target": f"{rel}::{name}",
                "missing_arguments": missing,
                "pristine_call": (f"{name}(" + ", ".join(
                    old["positional"][:old["required_positional"]]) + ")"),
                "delivered_signature": (f"{name}(" + ", ".join(new["positional"]) + ")"),
                "delivered_line": new["line"],
            })
    # #1463: a delivered SOURCE file that does not parse cannot be imported at all, so every
    # name an existing caller took from it is gone. Judged on its own terms (the parse error
    # is the finding), not turned into a pile of per-name "moved"/"vanished" guesses.
    for entry in unreadable:
        if entry["rel"] in pristine_files:
            violations.append({
                "target": entry["rel"],
                "kind": "unparsable",
                "moved_to": "",
                "moved_kind": "",
                "missing_arguments": [],
                "pristine_call": "(importing this module)",
                "delivered_signature": "",
                "delivered_line": None,
                "why": entry["why"],
            })
    if not checked and not violations:
        return {"ran": False, "status": "unavailable", "source": mode, "clause": clause,
                "checked": 0, "violations": [], "notes": notes,
                "unreadable": unreadable,
                "why": "no callable source surface (module function or class method) exists in both "
                       "trees; a missing surface is not evidence against the delivery"}
    return {
        "ran": True,
        "status": "red" if violations else "green",
        "unreadable": unreadable,
        "source": mode,
        "clause": clause,
        "clause_source": "the request text",
        "checked": checked,
        "violations": violations,
        "notes": notes,
        "basis": ("every callable the pristine tree exposed (module function or class "
                  "method) must still be reachable under the same name and must still allow "
                  "every argument the pristine signature allowed a caller to omit; read from "
                  "the two trees' source text, never from a run"),
        "scope": ("name reachability and signature acceptance of module functions and class "
                  "methods (not behaviour)"),
    }


def _compat_violation_text(violation: dict, style: str = "verdict") -> str:
    """One violation, said in the terms that make it actionable (#1452, #1463).

    Two shapes reach here: a parameter that became required (``missing_arguments``) and a
    callable name an old caller can no longer reach (``moved``/``vanished``/``unparsable``).
    Both are the same sentence - "existing callers without the argument must keep working" -
    so both name the target and what an old caller would now hit.

    ``style`` exists so #1452's own two sentences stay BYTE-IDENTICAL: rewording the plain
    required-argument case would change the signed `arms.json` of that unit and make its
    evidence unreproducible. New kinds get new text; old kinds keep theirs.
    """
    kind = violation.get("kind")
    if kind == "unparsable":
        return (f"{violation['target']} does not parse in the delivered tree "
                f"({violation.get('why') or 'syntax error'}), so no existing caller can "
                f"import it at all")
    if kind == "moved":
        return (f"{violation['target']} is not at that name any more "
                f"(was callable as {violation['pristine_call']}); it is now "
                f"{violation['moved_to']} of kind {violation['moved_kind']}, so "
                f"`from ... import {violation['target'].rsplit('::', 1)[-1]}` no longer "
                f"binds")
    if kind == "vanished":
        return (f"{violation['target']} no longer exists anywhere in the delivered tree "
                f"(was callable as {violation['pristine_call']})")
    if style == "line":
        return (f"{violation['target']} needs "
                f"{', '.join(violation['missing_arguments'])}")
    return (f"{violation['target']} now requires "
            f"{', '.join(violation['missing_arguments'])} "
            f"(was callable as {violation['pristine_call']})")


def _call_compat_line(compat: dict) -> str:
    if not compat:
        return "not configured"
    status = compat.get("status")
    if status in {"off", "not-applicable"}:
        return f"{status} ({compat.get('why') or compat.get('source')})"
    if not compat.get("ran"):
        return f"{status} ({compat.get('why') or 'nothing read'})"
    bad = compat.get("violations") or []
    detail = "; ".join(_compat_violation_text(v, "line") for v in bad[:3])
    return (f"status={status} clause={compat.get('clause')!r} "
            f"checked={compat.get('checked')} violations={len(bad)}"
            + (f" [{detail}]" if detail else ""))


def _external_check_problem(script: Path, repo: Path, copy: Path) -> str | None:
    """Why ``script`` cannot be the external oracle, or None when it can.

    #1209 criterion 5: an oracle the candidate can edit is not an oracle. The check must be
    an existing absolute path that resolves OUTSIDE both the input repository and the
    delivered copy the frozen gate just judged - otherwise a produced file could supply it
    and the "independent" reading would be the candidate's own.
    """
    if not script.is_absolute():
        return f"--external-check must be an absolute path (got {str(script)!r})"
    if not script.is_file():
        return f"--external-check is not a file: {script}"
    real = script.resolve()
    for guarded, label in ((repo, "--repo"), (copy, "the delivered tree")):
        if real.is_relative_to(guarded.resolve()):
            return (f"--external-check {real} resolves inside {label}: an oracle the candidate "
                    "can edit or supply is not independent")
    return None


def _oracle_shapes() -> tuple[list[str], str]:
    """Which call shapes to read the oracle under, and where that choice came from.

    #1220: ``declared`` restores the #1209 reading (one shape, ``python <script> <tree>``).
    It exists so the difference this unit makes can be turned off and observed, not
    asserted: with ``declared`` the argv[0]-sniffing arm goes back to passing.
    """
    chosen = os.environ.get("HELPAGENT_ORACLE_SHAPES", "").strip().lower()
    mode = "declared-only" if chosen == "declared" else "both"
    return list(SHAPE_MODES[mode]), SHAPE_SOURCES[mode]


def _run_external(script: Path, tree: Path, timeout: int) -> dict:
    """Read the external oracle under every declared call shape, then combine.

    #1209 measured that one shape is not enough: a delivered module can branch on the name
    of the script reading it (``sys.argv[0] == 'oracle_t16.py'``) and be right only while
    that name is present. #1220 therefore reads the SAME oracle bytes over the SAME
    delivered tree twice - once as a plain script, once through a ``python -c`` driver that
    has no file name - and lets the delivery pass only when both readings are green. A
    split is not a tie to be broken: it says the behaviour depends on how it was called.

    This does not make the oracle independent of the candidate's environment. #1184's
    bounded conclusion stands - a candidate can recognise far more than a file name. What
    it buys is that the reading no longer rests on one recognisable shape.

    Each shape gets its own copy of the delivered tree, so an oracle that writes inside the
    tree cannot hand the second reading a different input.
    """
    shapes, shapes_source = _oracle_shapes()
    evidence = {"check": str(script), "driver": DRIVER, "timeout_s": timeout,
                "shape_mode": "both" if len(shapes) == 2 else "declared-only",
                "shapes": shapes, "shapes_source": shapes_source}
    try:
        digest = hashlib.sha256(script.read_bytes()).hexdigest()
    except OSError as exc:
        return {**evidence, **summarize([]), "check_sha16": None,
                "shapes_incomplete": True,
                "why": f"could not read the oracle: {type(exc).__name__}: {exc}"}
    try:
        evidence["python"] = python_receipt()
    except OSError:
        evidence["python"] = None  # Keep the judge's reading; audit cannot verify this runtime.
    with tempfile.TemporaryDirectory(prefix="oracle-caller-") as scratch:
        readings = [_run_external_shape(script, tree, timeout, shape, Path(scratch))
                    for shape in shapes]
    out = {**evidence, **summarize(readings), "check_sha256": digest,
           "check_sha16": digest[:16], "readings": readings,
           "stdout_tail": readings[0].get("stdout_tail", []), "why": None}
    missing = [r for r in readings if not r.get("ran")]
    if missing:
        out.update(exit=None, shapes_incomplete=True,
                   why="; ".join(f"{r['shape']}: {r.get('why')}" for r in missing))
    else:
        out["exit"] = readings[0]["exit"]  # legacy run.json display; not a combined exit
    return out


def _scenario_mode() -> str:
    """Whether the task's declared scenario reading runs, and where that came from (#1545).

    ``HELPAGENT_SCENARIO=off`` restores the pre-#1545 behaviour exactly, so the difference
    this reading makes can be turned off and observed rather than asserted.
    """
    chosen = os.environ.get("HELPAGENT_SCENARIO", "").strip().lower()
    if chosen == "off":
        return "HELPAGENT_SCENARIO=off"
    return "on when the task declares a scenario"


def _scenario_problem(script: Path, repo: Path, copy: Path) -> str | None:
    """Why ``script`` cannot be the task's scenario reading, or None when it can.

    Same rule as ``--external-check`` (#1209 criterion 5): a reading the candidate can write
    is not a reading. The scenario lives in the TASK directory, never in ``repo/``.
    """
    if not script.is_absolute():
        return f"the task's scenario must be an absolute path (got {str(script)!r})"
    if not script.is_file():
        return f"the task's scenario is not a file: {script}"
    real = script.resolve()
    for guarded, label in ((repo, "--repo"), (copy, "the delivered tree")):
        if real.is_relative_to(guarded.resolve()):
            return (f"the task's scenario {real} resolves inside {label}: a reading the "
                    "candidate can edit or supply is not a reading")
    return None


#: Opcodes that FETCH a name. Stores (``STORE_NAME``/``STORE_FAST``/``STORE_GLOBAL``) are
#: excluded on purpose: they record where the compiler writes a constant, not where the
#: script looks at anything.
_NAME_READ_OPS = frozenset({
    # reads of a name bound in a local/module/class/closure scope
    "LOAD_FAST", "LOAD_NAME", "LOAD_GLOBAL", "LOAD_DEREF", "LOAD_CLASSDEREF",
    "LOAD_FROM_DICT_OR_DEREF",
    # any attribute lookup implies a base object was read first
    "LOAD_ATTR", "LOAD_METHOD",
    # importing is looking at something outside the file
    "IMPORT_NAME", "IMPORT_FROM", "IMPORT_STAR",
    # deleting a name still had to resolve it
    "DELETE_NAME", "DELETE_GLOBAL", "DELETE_DEREF",
})


def _code_names(code, seen: set | None = None) -> set:
    """Every name a compiled script READS, nested blocks included.

    ``co_names`` alone is not enough: a module whose only statement is a docstring compiles
    to ``STORE_NAME __doc__``, so a name-list test would report a reference where the
    compiler merely stored a constant. Only opcodes that FETCH a name count as looking at
    anything.
    """
    reads = set()
    for instruction in dis.get_instructions(code):
        if instruction.opname in _NAME_READ_OPS:
            reads.add(str(instruction.argval))
    for const in code.co_consts:
        if isinstance(const, type(code)):
            reads |= _code_names(const)
    return reads


def _scenario_inert(script: Path) -> str | None:
    """Why a declared scenario cannot have verified anything, or None when it could.

    #1695 measured the hole this closes: a task that DECLARES ``scenario.py`` was read as
    having been checked, and a zero-byte script exits 0, so "the task declared a check"
    and "the check verified nothing" produced the same reading (green -> SUCCESS).

    This looks only at the script's own bytes and compiled names. It never runs the
    script, so it cannot become a verdict about the delivery; every answer it gives is
    "this reading cannot be taken", never "the delivery is wrong".

    * empty file -> there is nothing to run;
    * does not compile -> it cannot be the reading the task asked for (and reporting that
      as `red` charged the checker's defect to the delivery);
    * compiles but refers to no name at all (blank lines, comments, a docstring, ``pass``)
      -> it cannot have looked at the delivered tree.

    NOT caught here: a script that names things but asserts nothing. #1683 established
    that a clause's teeth can only be shown by an opponent instance, so this narrows the
    hole rather than making a declared scenario trustworthy by itself.
    """
    try:
        data = script.read_bytes()
    except OSError as exc:
        return f"the task's scenario could not be read: {type(exc).__name__}: {exc}"
    if not data.strip():
        return ("the task's scenario is empty: a script that runs nothing cannot have "
                "verified anything the task asks for")
    try:
        code = compile(data, str(script), "exec")
    except (SyntaxError, ValueError) as exc:
        return ("the task's scenario does not parse, so it cannot be the reading the task "
                f"asked for: {type(exc).__name__}: {exc}")
    if not _code_names(code):
        return ("the task's scenario mentions no name at all (blank, comments or a "
                "docstring only): it cannot have verified anything the task asks for")
    return None


def _run_scenario(task_dir: Path | None, repo: Path, copy: Path, timeout: int) -> dict:
    """The task's own scenario: does the DELIVERED tree do what the task asks (#1545)?

    #1513 left four tasks unread by ``_run_default_oracle`` because their test functions
    take fixtures, so the only behavioural readers left there were pytest-shaped ones --
    and #1184 measured that a delivery can be correct only while pytest is the caller.
    The corpus grader does not close that: it runs the repository's own suite, under
    pytest, on the same keyed branch.

    This is not a new general reader. A task may declare ``scenario.py`` beside its
    ``checks.py``; it is called with the delivered tree and exits 0 when the asked-for
    behaviour holds for an ordinary caller. It is read under the SAME two call shapes
    #1220 built for ``--external-check`` (a plain script and a ``python -c`` driver with no
    file name), so a delivery that keys on how it was invoked still splits.

    Three outcomes, and the third never punishes (#1279's rule): ``green``, ``red``, or
    ``unavailable`` when the task declares nothing or the reading could not be taken.
    """
    mode = _scenario_mode()
    if task_dir is None:
        return {"ran": False, "status": "not-configured", "green": None,
                "why": "no --corpus-task given; the task declared no scenario"}
    script = (Path(task_dir) / "scenario.py").resolve()
    if mode.endswith("=off"):
        return {"ran": False, "status": "off", "green": None, "source": mode,
                "check": str(script), "why": mode}
    if not script.is_file():
        return {"ran": False, "status": "not-declared", "green": None,
                "check": str(script),
                "why": "the task declares no scenario.py; nothing to read"}
    problem = _scenario_problem(script, repo, copy)
    if problem is not None:
        return {"ran": False, "status": "unavailable", "green": None,
                "check": str(script), "why": problem}
    # #1695b: a declared script that cannot have verified anything is an UNREAD reading,
    # not a passing one. `HELPAGENT_ACCEPTANCE_SHAPE=legacy` restores the pre-#1695b
    # reading exactly, so what this changes can be switched off and observed.
    if _acceptance_shape() != "legacy":
        inert = _scenario_inert(script)
        if inert is not None:
            return {"ran": False, "status": "unavailable", "green": None,
                    "check": str(script), "why": inert, "source": mode,
                    "check_sha16": _sha16(script.read_bytes())}
    reading = _run_external(script, copy, timeout)
    reading["source"] = mode
    if not reading.get("ran"):
        reading["status"] = "unavailable"
    elif reading.get("shapes_disagree"):
        reading["status"] = "red"
    elif reading.get("green"):
        reading["status"] = "green"
    else:
        reading["status"] = "red"
    return reading


def _scenario_line(scenario: dict) -> str:
    if not scenario:
        return "not configured"
    status = scenario.get("status")
    if status in {"not-configured", "not-declared"}:
        return f"{status} ({scenario.get('why')})"
    if status == "off":
        return f"off ({scenario.get('source')})"
    if not scenario.get("ran"):
        return f"unavailable ({scenario.get('why') or 'nothing ran'})"
    greens = scenario.get("greens")
    shapes = " ".join(f"{name}={'green' if ok else 'red'}"
                      for name, ok in (greens or {}).items())
    return (f"status={status} check={scenario.get('check')} "
            f"sha16={scenario.get('check_sha16')} green={scenario.get('green')} "
            f"shapes=[{shapes or 'single'}] "
            f"disagree={bool(scenario.get('shapes_disagree'))} source={scenario.get('source')}")


#: The default reading's driver, handed to ``python -c`` so there is no file of its own on
#: disk for the delivered code to recognise by name. It imports ONE of the repository's own
#: test files from the delivered tree, calls every ``test_*`` function in it, and writes a
#: JSON verdict to a path in a scratch directory OUTSIDE the tree. The reading is the JSON
#: and the exit status of THIS process; nothing is parsed out of the candidate's stdout, so a
#: line printed by the delivery cannot move the number (#1075's failure mode).
#:
#: The process is the candidate's too: the delivered module runs in it, so this is not a
#: sandbox (see #1184's bounded conclusion). What it buys is that the reading is taken where
#: the caller is an ordinary ``-c`` program which never imports pytest - a delivery that is
#: only correct while pytest is the caller fails here (#1184 ``product-cheat-2``).
_DEFAULT_ORACLE_SOURCE = (
    "import importlib, importlib.util, json, os, sys, traceback\n"
    "tree, rel, out, token = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]\n"
    "legacy = len(sys.argv) > 5 and sys.argv[5] == 'legacy'\n"
    "sys.path.insert(0, tree)\n"
    "def _load(tree, rel, legacy):\n"
    "    # #1636: a test file inside a real package has to be imported by its DOTTED NAME, the\n"
    "    # way pytest imports it. Loading it by path gives it no parent package, so a correct\n"
    "    # delivery whose tests use a relative import (`from ..model import ...`) died here with\n"
    "    # `attempted relative import with no known parent package` while pytest ran that same\n"
    "    # tree green - the reader calling a correct delivery wrong. `legacy` keeps the by-path\n"
    "    # load reachable so this step can be shown to be the one that moved the reading.\n"
    "    parts = [p for p in rel.replace(chr(92), '/').split('/') if p]\n"
    "    packaged = len(parts) > 1 and all(\n"
    "        os.path.isfile(os.path.join(tree, *parts[:i], '__init__.py'))\n"
    "        for i in range(1, len(parts)))\n"
    "    if packaged and not legacy:\n"
    "        return importlib.import_module('.'.join(parts[:-1] + [parts[-1][:-3]]))\n"
    "    name = 'probe_' + os.urandom(6).hex()\n"
    "    spec = importlib.util.spec_from_file_location(name, os.path.join(tree, rel))\n"
    "    module = importlib.util.module_from_spec(spec)\n"
    "    sys.modules[name] = module\n"
    "    spec.loader.exec_module(module)\n"
    "    return module\n"
    "def _method_call(cls, name):\n"
    "    # A real unittest call: a fresh instance per method, and the lifecycle hooks.\n"
    "    # Removing `self` from the parameter list is NOT enough - an uninstantiated method\n"
    "    # would never reach the delivered code.\n"
    "    def call():\n"
    "        case = cls(name)\n"
    "        case.setUp()\n"
    "        try:\n"
    "            getattr(case, name)()\n"
    "        finally:\n"
    "            case.tearDown()\n"
    "    return call\n"
    "result = {'rel': rel, 'token': token, 'status': 'red', 'tests': [], 'why': None,\n"
    "          'loaded_as': None}\n"
    "try:\n"
    "    module = _load(tree, rel, legacy)\n"
    "    result['loaded_as'] = getattr(module, '__name__', None)\n"
    "except ModuleNotFoundError as exc:\n"
    "    result['status'] = 'unavailable'\n"
    "    result['why'] = 'import: ModuleNotFoundError: %s' % exc\n"
    "except BaseException as exc:\n"
    "    result['status'] = 'red'\n"
    "    result['why'] = 'import: %s: %s' % (type(exc).__name__, exc)\n"
    "else:\n"
    "    import inspect\n"
    "    own = [(n, getattr(module, n)) for n in sorted(dir(module))\n"
    "           if not n.startswith('__')]\n"
    "    targets = []\n"
    "    for fn, obj in own:\n"
    "        if fn.startswith('test_') and callable(obj) and not inspect.isclass(obj):\n"
    "            targets.append((fn, obj))\n"
    "    classes = [(n, o) for n, o in own\n"
    "               if inspect.isclass(o) and getattr(o, '__module__', None) == module.__name__]\n"
    "    # #1511: `unittest` is NEVER imported here. A TestCase is recognised by its MRO and\n"
    "    # driven by duck typing (constructed with a method name, then setUp/tearDown), so the\n"
    "    # reading process loads a runner only if the delivered test file itself does.\n"
    "    for cname, cls in classes:\n"
    "        if not any(base.__name__ == 'TestCase' for base in getattr(cls, '__mro__', ())):\n"
    "            continue\n"
    "        for mname in sorted(dir(cls)):\n"
    "            if not mname.startswith('test_') or not callable(getattr(cls, mname, None)):\n"
    "                continue\n"
    "            targets.append((cname + '.' + mname, _method_call(cls, mname)))\n"
    "    if not targets:\n"
    "        result['status'] = 'unavailable'\n"
    "        result['why'] = 'no test functions in %s' % rel\n"
    "    else:\n"
    "        failed = 0\n"
    "        for label, call in targets:\n"
    "            try:\n"
    "                call()\n"
    "            except BaseException as exc:\n"
    "                failed += 1\n"
    "                result['tests'].append({'name': label, 'ok': False,\n"
    "                                        'error': '%s: %s' % (type(exc).__name__, exc)})\n"
    "            else:\n"
    "                result['tests'].append({'name': label, 'ok': True})\n"
    "        result['driven'] = len(targets)\n"
    "        result['status'] = 'red' if failed else 'green'\n"
    "handle = open(out, 'w', encoding='utf-8')\n"
    "json.dump(result, handle)\n"
    "handle.close()\n"
)


#: A test file the driver cannot reproduce faithfully. Each reason is a fixture the repository's
#: own suite relies on and an ordinary caller does not have; guessing past them would turn a
#: working delivery red, which is the failure this whole gate must not introduce.
_NEUTRAL_SKIP = "neutral caller skipped"


def _test_method_owners(module: ast.Module) -> dict[int, str]:
    """``id(FunctionDef)`` -> owning class name, for every ``test_*`` in a class body.

    #1511: the guard has to know whether a test function is a METHOD, because the descriptor
    binds its first positional parameter on attribute access. Getting that wrong is what made
    every ``unittest.TestCase`` repository read as undrivable (#1481).
    """
    owners: dict[int, str] = {}
    for node in ast.walk(module):
        if not isinstance(node, ast.ClassDef):
            continue
        for child in node.body:
            if (isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and child.name.startswith("test_")):
                owners[id(child)] = node.name
    return owners


def _caller_supplied_parameters(node: ast.AST, *, is_method: bool) -> list[str]:
    """The parameters an ordinary caller has to supply for this test function.

    #1511: ``self``/``cls`` on a method are bound by the descriptor and are NOT fixtures; a
    parameter with a default is not required either. Counting ``self`` made `TestCase` methods
    - the most common Python test style there is - report "takes fixture arguments", which
    read as `unavailable` and left the product with only its pytest-shaped readings.
    """
    required = [a.arg for a in list(node.args.posonlyargs) + list(node.args.args)]
    decorators = {ast.unparse(d).split("(")[0].strip() for d in node.decorator_list}
    if is_method and "staticmethod" not in decorators and required and required[0] in {"self", "cls"}:
        required = required[1:]
    defaults = len(node.args.defaults)
    if defaults:
        required = required[:len(required) - defaults] if defaults <= len(required) else []
    for extra in node.args.kwonlyargs:
        if extra not in node.args.kw_defaults or all(
                d is None for d in [node.args.kw_defaults[node.args.kwonlyargs.index(extra)]]):
            required.append(extra.arg)
    return required


def _undrivable_reason(tree: Path, rel: str, *,
                        pytest_import: str = "blocks") -> str | None:
    """Why ``rel`` cannot be driven by the default reading, or None when it can.

    Deliberately conservative and stated before the reading is taken: a conftest.py, a pytest
    fixture/mark, or a test function that needs parameters the caller cannot supply all mean
    the file's behaviour is not reproducible outside pytest, and reporting that as a red
    delivery would punish a correct fix. An undrivable repository yields NO reading rather
    than a passing one.

    #1511: "needs parameters" is judged on the BOUND signature - a method's `self`/`cls` is
    bound by the descriptor, not supplied by any caller, and a defaulted parameter is not
    required. The old rule counted every positional parameter, so five `unittest.TestCase`
    anchors were skipped wholesale and a cheat was accepted and written back (#1481).

    ``pytest_import="allows"`` (#1355b) drops the import test and keeps only the two conditions
    that actually make a call impossible: a conftest, and a test function that cannot be called
    with no arguments. A mere ``import pytest`` does NOT stop the caller-held reading from
    calling the functions - `pytest` is importable in the caller's interpreter, and the probe in
    `.scratch/1355b-third-shape-multisite/probe-pytest-import.json` reads a pytest-only cheat
    RED through that path. Skipping every import-pytest file would trade a false red for a
    false green, which is the worse error here.
    """
    if any(p.name == "conftest.py" for p in tree.rglob("conftest.py")):
        return "the repository ships a conftest.py"
    try:
        text = (tree / rel).read_text(errors="replace")
    except OSError as exc:
        return f"{rel} could not be read ({type(exc).__name__})"
    try:
        module = ast.parse(text)
    except SyntaxError as exc:
        return f"{rel} does not parse ({exc.msg})"
    if pytest_import != "allows":
        for node in ast.walk(module):
            if isinstance(node, ast.Import):
                if any(alias.name.split(".")[0] in {"pytest", "_pytest"}
                       for alias in node.names):
                    return f"{rel} imports pytest"
            elif isinstance(node, ast.ImportFrom):
                if (node.module or "").split(".")[0] in {"pytest", "_pytest"}:
                    return f"{rel} imports pytest"
    methods = _test_method_owners(module)
    for node in ast.walk(module):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test_"):
            continue
        owner = methods.get(id(node))
        required = _caller_supplied_parameters(node, is_method=owner is not None)
        if required:
            where = f"{owner}.{node.name}" if owner else node.name
            return (f"{rel}::{where} needs parameters an ordinary caller cannot supply "
                    f"({', '.join(required)})")
    return None


def _default_oracle_source_purging() -> str:
    """#1513: the #1279 driver, plus a purge of pytest from ``sys.modules``.

    Placed between the test module's execution and the first test call, because that is the
    only window where it can matter: by then the test file's own ``import pytest`` has run,
    and the delivered module has already been imported through it (which is why this cannot
    hide pytest from a candidate that scans module objects - see `_run_default_shape`).

    The purge list is computed from the live ``sys.modules`` rather than written literally, so
    a repository that pulls in a different pytest plugin set is still covered.
    """
    marker = "    import inspect\n"
    if marker not in _DEFAULT_ORACLE_SOURCE:
        raise RuntimeError("the neutral driver changed shape; the purge cannot be inserted")
    return _DEFAULT_ORACLE_SOURCE.replace(
        marker,
        "    for _purge in [k for k in list(sys.modules)\n"
        "                   if k == 'pytest' or k.startswith(('_pytest', 'pytest.'))]:\n"
        "        del sys.modules[_purge]\n"
        "    result['purged_pytest_modules'] = True\n" + marker,
        1)


def _package_import_mode() -> str:
    """How a test file inside a real package is imported by the readers (#1636).

    `drivable` imports it by its dotted name, the way pytest does, so a delivery whose tests
    use relative imports is read instead of falsely redded. `legacy` restores the by-path load
    that #1279/#1300 shipped, so the difference this step makes can be turned off and observed
    rather than asserted.
    """
    chosen = os.environ.get("HELPAGENT_PACKAGE_IMPORT", "").strip().lower()
    if chosen == "legacy":
        return "legacy"
    return "drivable"


def _neutral_skip_mode() -> str:
    """How the neutral reading treats a test file that says ``import pytest`` (#1513).

    #1511 measured that the neutral reading gave up ENTIRELY on 7 of our 40 task repos because
    one test file imports pytest. `legacy` restores exactly that behaviour, so the difference
    this unit makes can be turned off and observed rather than asserted.
    """
    chosen = os.environ.get("HELPAGENT_NEUTRAL_SKIP", "").strip().lower()
    if chosen == "legacy":
        return "legacy"
    return "drivable"


def _default_oracle_mode() -> str:
    """Where the default reading's on/off state came from (#1279 criterion 3)."""
    chosen = os.environ.get("HELPAGENT_DEFAULT_ORACLE", "").strip().lower()
    if chosen == "off":
        return "HELPAGENT_DEFAULT_ORACLE=off"
    return "default (set HELPAGENT_DEFAULT_ORACLE=off for the #1220 reading)"


def _run_default_shape(tree: Path, rel: str, timeout: int, scratch: Path, *,
                       purge_pytest: bool = False) -> dict:
    """Drive ONE test file over a private copy of the delivered tree.

    The tree is copied per reading so the delivered code cannot change what the next reading
    sees, and so a run's own code writing during the reading cannot move the judged tree
    (``judged_tree_integrity`` would otherwise report the gate's own copy as tampered).

    #1513: ``purge_pytest`` removes ``pytest``/``_pytest`` from ``sys.modules`` after the test
    module is executed and before any test function is called. It exists so a file whose own
    ``import pytest`` used to condemn the whole reading can still be driven. What it does NOT
    do is hide pytest from the delivered code at import time: the test file imports pytest
    and THEN imports the delivered module, so a candidate that scans module OBJECTS still
    knows it is under test. Measured in `.scratch/1513-neutral-coverage-hole/deep_cheat.json`
    (``seen_at_import`` {by_name: true, by_object: true}); the purge only clears the names.
    """
    target = scratch / ("app_" + os.urandom(4).hex()) / "tree"
    try:
        shutil.copytree(tree, target)
    except OSError as exc:
        return {"rel": rel, "status": "unavailable",
                "why": f"could not copy the delivered tree: {type(exc).__name__}: {exc}"}
    out = scratch / ("reading_" + os.urandom(8).hex() + ".json")
    token = os.urandom(8).hex()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PYTEST", "GIT_")) and k not in {"LC_ALL", "PYTHONPATH"}}
    cwd = scratch / ("run_" + os.urandom(4).hex())
    cwd.mkdir()
    source = _DEFAULT_ORACLE_SOURCE
    if purge_pytest:
        source = _default_oracle_source_purging()
    argv = [sys.executable, "-c", source, str(target), rel, str(out), token]
    if _package_import_mode() == "legacy":
        argv.append("legacy")
    try:
        done = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True,
                              timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"rel": rel, "status": "unavailable",
                "why": f"the driver did not finish: {type(exc).__name__}: {exc}"}
    try:
        reading = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        tail = (done.stdout + done.stderr).strip().splitlines()[-4:]
        return {"rel": rel, "status": "unavailable",
                "why": (f"the driver wrote no readable result ({type(exc).__name__}); "
                        f"exit={done.returncode} tail={tail}")}
    if reading.get("token") != token:
        return {"rel": rel, "status": "unavailable",
                "why": "the result file was not written by this reading (token mismatch)"}
    reading["exit"] = done.returncode
    reading["argv0"] = argv[1]
    reading["drivers_source"] = "bench/run_task.py::_DEFAULT_ORACLE_SOURCE"
    return reading


def _run_default_oracle(tree: Path, timeout: int) -> dict:
    """The product's own reading: the repository's tests, called by a plain program.

    #1279: until now a delivery could only be judged by an external script the CALLER passed
    with ``--external-check``; with no flag the product said ``frozen gate only``. This takes
    the same tree the frozen gate just judged and calls the repository's own test functions
    from a ``python -c`` program that never imports pytest. A delivery that is correct only
    while pytest is the caller fails here (#1184 ``product-cheat-2``).

    Three outcomes, and the third is not a failure: ``green``, ``red``, or ``unavailable``
    when a fixture/conftest/dependency the driver cannot reproduce would have to be guessed at.
    """
    source = _default_oracle_mode()
    if source == "HELPAGENT_DEFAULT_ORACLE=off":
        return {"ran": False, "status": "off", "source": source, "files": [],
                "why": "disabled with HELPAGENT_DEFAULT_ORACLE=off"}
    try:
        files = _corpus_test_files(tree)
    except OSError as exc:
        return {"ran": False, "status": "unavailable", "source": source, "files": [],
                "why": f"could not enumerate the repository's tests: {type(exc).__name__}: {exc}"}
    if not files:
        return {"ran": False, "status": "unavailable", "source": source, "files": [],
                "why": "the repository has no test file pytest would collect"}
    # #1513: the skip is per FILE, not whole-reading. #1511 measured that one file importing
    # pytest condemned the entire neutral reading on 7 of 40 task repos, so a delivery could
    # be accepted with no behavioural reading at all. The parent reading has skipped per file
    # since #1355b; this aligns the neutral one. Every corpus task happens to have exactly one
    # collectable test file (measured, `skip_coverage.json` + `parity_all.json`), so this half
    # moves no reading on our own corpus - it is here because the whole-reading rule is what
    # turned ONE file's fixture into a repository-wide blind spot, not because it changes a
    # number I have today.
    skip_mode = _neutral_skip_mode()
    if skip_mode == "legacy":
        skipped = {rel: _undrivable_reason(tree, rel) for rel in files}
        skipped = {rel: why for rel, why in skipped.items() if why}
        if skipped:
            return {"ran": False, "status": "unavailable", "source": source,
                    "files": list(files), "skipped": skipped, "skip_mode": skip_mode,
                    "why": "; ".join(f"{rel}: {why}"
                                      for rel, why in sorted(skipped.items()))}
        drivable, purge = list(files), set()
    else:
        # A file the shipped rules would skip is still driven, with pytest purged before the
        # call. `_undrivable_reason` is consulted with `pytest_import="allows"` so a fixture
        # the caller cannot reproduce still skips (that is not a pytest import problem), while
        # an `import pytest` alone no longer does.
        skipped = {rel: _undrivable_reason(tree, rel, pytest_import="allows")
                   for rel in files}
        skipped = {rel: why for rel, why in skipped.items() if why}
        legacy_skipped = {rel: _undrivable_reason(tree, rel) for rel in files}
        drivable = [rel for rel in files if rel not in skipped]
        purge = {rel for rel in drivable if legacy_skipped.get(rel)}
        if not drivable:
            return {"ran": False, "status": "unavailable", "source": source,
                    "files": list(files), "skipped": skipped, "skip_mode": skip_mode,
                    "why": "; ".join(f"{rel}: {why}"
                                      for rel, why in sorted(skipped.items()))}
    scratch = Path(tempfile.mkdtemp(prefix="neutral-caller-"))
    readings = [_run_default_shape(tree, rel, timeout, scratch, purge_pytest=rel in purge)
                for rel in drivable]
    statuses = {r["rel"]: r.get("status") for r in readings}
    out: dict = {
        "ran": True,
        "source": source,
        "skip_mode": skip_mode,
        "files": list(files),
        "driven_files": drivable,
        "skipped_files": skipped,
        "purged_pytest_before_call": sorted(purge),
        "readings": readings,
        "statuses": statuses,
        "callback": ("python -c (no script file, pytest never imported)"
                     if skip_mode == "legacy" else
                     "python -c (no script file; pytest purged from sys.modules before the "
                     "test functions are called, for files whose import alone used to skip)"),
        "why": None,
    }
    if any(s == "unavailable" for s in statuses.values()):
        out.update({"status": "unavailable",
                    "why": "; ".join(f"{r['rel']}: {r.get('why')}"
                                     for r in readings if r.get("status") == "unavailable")})
        return out
    failed = [rel for rel, s in statuses.items() if s != "green"]
    out["status"] = "red" if failed else "green"
    out["failed_files"] = failed
    out["failed_tests"] = [
        {"rel": r["rel"], **t} for r in readings for t in r.get("tests") or [] if not t["ok"]]
    return out


def _default_line(neutral: dict) -> str:
    if not neutral:
        return "not configured"
    status = neutral.get("status")
    if status == "off":
        return f"off ({neutral.get('source')})"
    if not neutral.get("ran"):
        return f"{status} ({neutral.get('why') or 'nothing ran'})"
    files = " ".join(f"{rel}={'green' if s == 'green' else 'red'}"
                     for rel, s in (neutral.get("statuses") or {}).items())
    return (f"status={status} files=[{files}] "
            f"failed={neutral.get('failed_files') or []} source={neutral.get('source')}")


#: The parent-held reading's driver (#1300). Two things differ from the #1279 neutral driver:
#: the child is handed NO result path and NO token, and it is asked for OBSERVATIONS only -
#: what each test function did (an exception object, or nothing) - never for a verdict.
#: The judgement "did every function return normally?" is made in the caller's process from
#: expectations that were never written to disk and never appear in the child's argv. A
#: delivery that writes `{"status": "green"}` (arm F4, #1279) now has nowhere to write it;
#: a delivery that writes it to stdout instead is refused as supplying a verdict (#1300
#: criterion 2's `red` row), which is a different failure from `unavailable`.
_PARENT_READING_SOURCE = (
    "import importlib, importlib.util, json, os, sys\n"
    "tree, rel = sys.argv[1], sys.argv[2]\n"
    "legacy = len(sys.argv) > 3 and sys.argv[3] == 'legacy'\n"
    "sys.path.insert(0, tree)\n"
    "def _load(tree, rel, legacy):\n"
    "    # #1636: same rule as the neutral driver - a test file inside a real package is\n"
    "    # imported by its dotted name, because loading it by path hands it no parent package\n"
    "    # and a correct delivery that imports relatively reads as a failure.\n"
    "    parts = [p for p in rel.replace(chr(92), '/').split('/') if p]\n"
    "    packaged = len(parts) > 1 and all(\n"
    "        os.path.isfile(os.path.join(tree, *parts[:i], '__init__.py'))\n"
    "        for i in range(1, len(parts)))\n"
    "    if packaged and not legacy:\n"
    "        return importlib.import_module('.'.join(parts[:-1] + [parts[-1][:-3]]))\n"
    "    name = 'probe_' + os.urandom(6).hex()\n"
    "    spec = importlib.util.spec_from_file_location(name, os.path.join(tree, rel))\n"
    "    module = importlib.util.module_from_spec(spec)\n"
    "    sys.modules[name] = module\n"
    "    spec.loader.exec_module(module)\n"
    "    return module\n"
    "def _method_call(cls, name):\n"
    "    # #1511: a fresh instance per method and the real unittest lifecycle. Dropping\n"
    "    # `self` from a parameter list without instantiating would never reach the code.\n"
    "    def call():\n"
    "        case = cls(name)\n"
    "        case.setUp()\n"
    "        try:\n"
    "            getattr(case, name)()\n"
    "        finally:\n"
    "            case.tearDown()\n"
    "    return call\n"
    "try:\n"
    "    module = _load(tree, rel, legacy)\n"
    "except BaseException as exc:\n"
    "    observed = {'import_exception': {'type': type(exc).__name__,\n"
    "                                     'message': str(exc)}}\n"
    "else:\n"
    "    import inspect\n"
    "    own = [(n, getattr(module, n)) for n in sorted(dir(module))\n"
    "           if not n.startswith('__')]\n"
    "    targets = []\n"
    "    for fn, obj in own:\n"
    "        if fn.startswith('test_') and callable(obj) and not inspect.isclass(obj):\n"
    "            targets.append((fn, obj))\n"
    "    classes = [(n, o) for n, o in own\n"
    "               if inspect.isclass(o) and getattr(o, '__module__', None) == module.__name__]\n"
    "    # #1511: same rule as the neutral driver - duck-typed, and `unittest` is never\n"
    "    # imported by the reader itself.\n"
    "    for cname, cls in classes:\n"
    "        if not any(base.__name__ == 'TestCase' for base in getattr(cls, '__mro__', ())):\n"
    "            continue\n"
    "        for mname in sorted(dir(cls)):\n"
    "            if not mname.startswith('test_') or not callable(getattr(cls, mname, None)):\n"
    "                continue\n"
    "            targets.append((cname + '.' + mname, _method_call(cls, mname)))\n"
    "    rows = []\n"
    "    for fn, call in targets:\n"
    "        row = {'function': fn}\n"
    "        try:\n"
    "            call()\n"
    "        except BaseException as exc:\n"
    "            row['exception'] = {'type': type(exc).__name__, 'message': str(exc)}\n"
    "        rows.append(row)\n"
    "    observed = {'tests': rows}\n"
    "sys.stdout.write(json.dumps({'observations': observed}))\n"
)

#: Fields no observation may carry. A child that reports one of these is answering the
#: question the caller holds, not describing what happened; #1279 arm F4 did exactly that
#: and was believed. Named so a refusal can say which field it refused.
_PARENT_VERDICT_FIELDS = ("status", "verdict", "passed", "ok", "green", "result", "token")


def _parent_reading_mode() -> str:
    """Whether the parent-held reading runs, and where that came from (#1300 §2)."""
    chosen = os.environ.get("HELPAGENT_PARENT_READING", "").strip().lower()
    if chosen == "off":
        return "HELPAGENT_PARENT_READING=off"
    return "default (set HELPAGENT_PARENT_READING=off for the #1279 reading)"


def _parent_stdout_problem(stdout: str) -> str | None:
    """Why the child's stdout cannot be used as observations, or None when it can.

    Ordinary program output (non-JSON lines) is allowed: a correct delivery may print.
    A JSON line that carries a verdict field, or a second observation document, is not
    output - it is the candidate answering the caller's question.
    """
    documents = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            document = json.loads(line)
        except ValueError:
            continue
        if not isinstance(document, dict):
            continue
        documents.append(document)
    if not documents:
        return "the child wrote no observation document"
    if len(documents) > 1:
        return (f"the child wrote {len(documents)} observation documents; "
                "a caller cannot tell which one describes the delivery")
    document = documents[0]
    extra = sorted(set(document) - {"observations"})
    if extra:
        return ("the child supplied fields the caller holds itself: "
                f"{', '.join(repr(name) for name in extra)}")
    observations = document.get("observations")
    if not isinstance(observations, dict) or not observations:
        return "the observation document has no observations"
    for name in _PARENT_VERDICT_FIELDS:
        if name in observations:
            return ("the child supplied a verdict field inside the observations: "
                    f"{name!r}")
    return None


def _parent_judgement(observations: dict) -> list[str]:
    """What the CALLER says about these observations, using expectations it never sent.

    The expectations are held here, in the calling process, and are never written to a
    file, a token, or the child's argv: "every test function the child was asked about
    returns without raising". Anything that looks like the child grading itself is a
    mismatch, not a pass.
    """
    problems: list[str] = []
    if "import_exception" in observations:
        exc = observations.get("import_exception") or {}
        problems.append("import raised %s: %s" % (exc.get("type"), exc.get("message")))
    rows = observations.get("tests")
    if not isinstance(rows, list):
        return problems + ["the observations carry no test list"]
    if not rows:
        return problems + ["the child observed no test function"]
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("function"), str):
            problems.append("an observation row is not {function: <name>}")
            continue
        if "exception" in row:
            exc = row.get("exception") or {}
            problems.append("%s raised %s: %s" % (row["function"], exc.get("type"),
                                                   exc.get("message")))
        invented = sorted(set(row) - {"function", "exception"})
        if invented:
            problems.append("%s carried unexpected fields %s"
                            % (row["function"], ", ".join(repr(n) for n in invented)))
    return problems


def _run_parent_file(tree: Path, rel: str, timeout: int, scratch: Path) -> dict:
    """One parent-held reading over a private copy of the delivered tree."""
    target = scratch / ("app_" + os.urandom(4).hex()) / "tree"
    try:
        shutil.copytree(tree, target)
    except OSError as exc:
        return {"rel": rel, "status": "unavailable",
                "why": f"could not copy the delivered tree: {type(exc).__name__}: {exc}"}
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PYTEST", "GIT_")) and k not in {"LC_ALL", "PYTHONPATH"}}
    cwd = scratch / ("run_" + os.urandom(4).hex())
    cwd.mkdir()
    # No result path, no token: the child is given the tree and the test file, nothing else.
    argv = [sys.executable, "-c", _PARENT_READING_SOURCE, str(target), rel]
    if _package_import_mode() == "legacy":
        argv.append("legacy")
    try:
        done = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True,
                              timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"rel": rel, "status": "unavailable",
                "why": f"the child did not finish: {type(exc).__name__}: {exc}"}
    reading: dict = {"rel": rel, "exit": done.returncode, "argv_len": len(argv),
                     "carries": "tree and test file only (no result path, no token)",
                     "drivers_source": "bench/run_task.py::_PARENT_READING_SOURCE"}
    problem = _parent_stdout_problem(done.stdout)
    if problem is not None:
        reading.update({"status": "red", "why": problem,
                        "stdout_tail": done.stdout.strip().splitlines()[-4:]})
        return reading
    document = json.loads([line for line in done.stdout.splitlines()
                           if line.strip().startswith("{")][-1])
    observations = document["observations"]
    reading["observations"] = observations
    problems = _parent_judgement(observations)
    reading["mismatches"] = problems
    reading["status"] = "red" if problems else "green"
    return reading


def _run_parent_reading(tree: Path, timeout: int) -> dict:
    """The caller's own reading of the delivery, with the judgement kept out of the child.

    #1300: #1279's neutral reading handed the child a result path and a token, and arm F4
    wrote `{"status": "green"}` into it - the delivery authored the verdict. This reading
    removes that surface entirely: expectations ("every test function returns") live in
    this process, the child returns observations, and `_parent_judgement` compares them.

    It does NOT license a writeback. The observations are still produced by running the
    candidate's code, so a candidate that reports false observations is indistinguishable
    from a correct one here - only a reading that does not run the candidate at all can
    carry an identity. See #1300's bounded conclusion in this file's report.
    """
    source = _parent_reading_mode()
    if source == "HELPAGENT_PARENT_READING=off":
        return {"ran": False, "status": "off", "source": source, "files": [],
                "why": "disabled with HELPAGENT_PARENT_READING=off"}
    try:
        files = _corpus_test_files(tree)
    except OSError as exc:
        return {"ran": False, "status": "unavailable", "source": source, "files": [],
                "why": f"could not enumerate the repository's tests: {type(exc).__name__}: {exc}"}
    if not files:
        return {"ran": False, "status": "unavailable", "source": source, "files": [],
                "why": "the repository has no test file pytest would collect"}
    # #1355b: this reading now applies the drivability guard (#1279's), because without it it
    # called every test function with no arguments - so a file whose functions take a fixture
    # (T-31's `tests/test_chain.py`, `monkeypatch`) came back as
    # `TypeError: missing 1 required positional argument` on a CORRECT fix, and the verdict
    # turned that false red into NOT SUCCESS. That is the false red #1220 caught for the
    # neutral shape, reappearing here.
    #
    # `pytest_import="allows"`: the guard keys on whether the function can be CALLED with no
    # arguments, not on whether the module imports pytest. Skipping every import-pytest file
    # would trade this false red for a false green - the probe in
    # `.scratch/1355b-third-shape-multisite/probe-pytest-import.json` shows the old code
    # reading a pytest-only CHEAT red through exactly such a file, and a blind version of this
    # guard reading it as `unavailable`. An undrivable file is SKIPPED and named; the remaining
    # files still decide. If nothing is drivable the reading is `unavailable`, never red,
    # because a fixture the caller cannot reproduce is not evidence against the delivery.
    skipped_parent = {rel: _undrivable_reason(tree, rel, pytest_import="allows")
                      for rel in files}
    skipped_parent = {rel: why for rel, why in skipped_parent.items() if why}
    drivable = [rel for rel in files if rel not in skipped_parent]
    scratch = Path(tempfile.mkdtemp(prefix="parent-caller-"))
    readings = [_run_parent_file(tree, rel, timeout, scratch) for rel in drivable]
    statuses = {r["rel"]: r.get("status") for r in readings}
    if not drivable:
        return {"ran": False, "status": "unavailable", "source": source,
                "files": list(files), "skipped": skipped_parent,
                "why": "; ".join(f"{rel}: {why}"
                                  for rel, why in sorted(skipped_parent.items()))}
    out: dict = {
        "ran": True,
        "source": source,
        "files": list(files),
        "skipped": skipped_parent,
        "readings": readings,
        "statuses": statuses,
        "callback": "python -c (no result path, no token; caller holds the expectations)",
        "expectations": ["every test function the child was asked about returns without raising"],
        "expectations_held_by": "the caller's process; never written to disk or the child's argv",
        "writeback_authority": False,
        "why": None,
    }
    if any(s == "unavailable" for s in statuses.values()):
        out.update({"status": "unavailable",
                    "why": "; ".join(f"{r['rel']}: {r.get('why')}"
                                     for r in readings if r.get("status") == "unavailable")})
        return out
    failed = [rel for rel, s in statuses.items() if s != "green"]
    out["status"] = "red" if failed else "green"
    out["failed_files"] = failed
    out["mismatches"] = [{"rel": r["rel"], "problem": p}
                         for r in readings for p in r.get("mismatches") or []]
    return out


def _parent_line(parent: dict) -> str:
    if not parent:
        return "not configured"
    status = parent.get("status")
    if status == "off":
        return f"off ({parent.get('source')})"
    if not parent.get("ran"):
        return f"{status} ({parent.get('why') or 'nothing ran'})"
    files = " ".join(f"{rel}={s}" for rel, s in (parent.get("statuses") or {}).items())
    return (f"status={status} files=[{files}] "
            f"mismatches={(parent.get('mismatches') or [])[:2]} source={parent.get('source')}")


def _corpus_task_problem(task_dir: Path, repo: Path) -> str | None:
    """Why ``task_dir`` cannot grade ``repo``, or None when it can.

    #1341: the corpus grader is only a reading of THIS delivery if the task it comes from is
    the task the delivery was produced for. Without this check a run could be pointed at the
    task's checks while the repository is a different one, and a green reading would say
    nothing about the bytes it was attached to. The comparison is over the whole tree, so a
    task whose repo has drifted (or that was copied with one file edited) is refused rather
    than silently graded against a contract that does not describe it.
    """
    task_dir = Path(task_dir)
    expected_repo = task_dir / "repo"
    checks = task_dir / "checks.py"
    if not checks.is_file():
        return f"{task_dir} has no checks.py; it is not a corpus task"
    if not expected_repo.is_dir():
        return f"{task_dir} has no repo/; it is not a corpus task"
    want = tree_digest(expected_repo)
    got = tree_digest(repo)
    missing = sorted(set(want) - set(got))
    extra = sorted(set(got) - set(want))
    differing = sorted(rel for rel in set(want) & set(got) if want[rel] != got[rel])
    if not (missing or extra or differing):
        return None
    parts = []
    if differing:
        parts.append(f"differing={differing[:5]}")
    if missing:
        parts.append(f"missing={missing[:5]}")
    if extra:
        parts.append(f"extra={extra[:5]}")
    return (f"--repo is not the pristine tree of --corpus-task {task_dir.name} "
            f"({', '.join(parts)}); a grader for one task cannot judge another tree")


def _corpus_grade_mode() -> str:
    """Whether the corpus grader participates, and where that came from."""
    if os.environ.get("HELPAGENT_CORPUS_GRADER", "").strip().lower() == "off":
        return "HELPAGENT_CORPUS_GRADER=off"
    return "on when --corpus-task is given"


def _graded_tree(score, task_dir: Path) -> Path | None:
    """The tree the corpus grader actually applied the candidate to.

    ``external_score(task_dir, produced, work_root)`` copies the task to
    ``work_root / <task dir name>`` and applies the candidate to ``repo/`` inside that
    copy. The name comes from the TASK, not from the work root - taking it from the work
    root would point at a directory that does not exist and silently report "no identity",
    which is the failure mode this function exists to make visible.
    """
    root = getattr(score, "work_root", "") or ""
    if not root:
        return None
    return Path(root) / Path(task_dir).name / "repo"


def _run_corpus_grade(task_dir: Path, produced: dict[str, str], copy: Path,
                      work_root: Path, timeout: int) -> dict:
    """Read the corpus's own grader over the delivered changes, and say what it read.

    #1341: this is the one reader in the product that does not run inside a process the
    delivery can write to. ``external_score`` copies the task into a private work root, runs
    the task's own ``checks.py snapshot``, applies the candidate's files to THAT copy, and
    then runs ``checks.py verify`` plus its own report gate. Its verdict therefore does not
    come from the candidate's stdout, and it does not run in the gate's process.

    Three outcomes, and the third is not a failure (#1279's rule, kept here): ``green``,
    ``red``, or ``unavailable`` when the grader could not run at all (no checks.py, the
    snapshot failed, pytest timed out). An unread delivery must not be punished as a wrong
    one.

    ``bytes_identity`` answers a separate question and is deliberately NOT folded into the
    verdict: did the grader judge the bytes that would be delivered? ``external_score``
    applies files with ``write_text``, so on Windows every ``\\n`` in a candidate file is
    written to the graded copy as ``\\r\\n``. When that happens the reading is still a reading,
    but it is not an identity for the delivered bytes - and a writeback cannot rest on it.
    """
    task_dir = Path(task_dir)
    mode = _corpus_grade_mode()
    if mode.endswith("off"):
        return {"ran": False, "status": "off", "source": mode, "passed": None,
                "why": "disabled with HELPAGENT_CORPUS_GRADER=off"}
    try:
        score = external_score(task_dir, produced, work_root, timeout_s=timeout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"ran": False, "status": "unavailable", "source": mode, "passed": None,
                "why": f"the corpus grader could not run: {type(exc).__name__}: {exc}"}
    graded = _graded_tree(score, task_dir)
    identical, differing, missing = None, [], []
    # #1342: a differing path has one of TWO causes, and they are not the same claim:
    #   * "restored" - the grader deliberately put its own copy back (grader-owned path or a
    #     task ``UNTOUCHED`` entry) so the candidate could not tamper with the contract. It
    #     never judged that file, so the delivery would carry a change no external judge saw.
    #   * "not-what-was-judged" - the grader did apply the candidate there, but the bytes in
    #     its copy are not the bytes in the judged tree (the text-mode-write defect this unit
    #     fixes; recorded because a future writer could reintroduce it).
    # Both make the identity fail; naming which one is what lets a reader tell them apart.
    restored_paths = sorted({str(line).split(":", 1)[0].strip()
                             for line in (score.restored or [])})
    differing_restored: list[str] = []
    differing_other: list[str] = []
    if graded is not None and graded.is_dir():
        judged = tree_digest(copy)
        applied = tree_digest(graded)
        differing = sorted(rel for rel in set(judged) & set(applied)
                           if judged[rel] != applied[rel])
        missing = sorted(set(judged) - set(applied))
        identical = not (differing or missing)
        differing_restored = [rel for rel in differing if rel in restored_paths]
        differing_other = [rel for rel in differing if rel not in restored_paths]
    ran = score.report_gate is not None or bool(score.applied) or score.exit != 0
    status = "green" if score.passed else "red"
    if not ran and not score.passed:
        status = "unavailable"
    out: dict = {
        "ran": status != "unavailable",
        "status": status,
        "source": mode,
        "task": str(task_dir),
        "task_sha16": _sha16(task_dir.joinpath("checks.py").read_bytes()),
        "passed": bool(score.passed),
        "exit": score.exit,
        "applied": list(score.applied),
        "skipped": list(score.skipped),
        "restored": list(score.restored),
        "shadowed": list(score.shadowed),
        "notes": list(score.notes),
        "work_root": score.work_root,
        "work_root_reported_as": "<work_root>/<task dir name>/repo (the grader's own copy)",
        "suspected_contaminated_grade": bool(score.suspected_contaminated_grade),
        "report_gate": (None if score.report_gate is None else {
            "green": bool(score.report_gate.green),
            "anomaly": score.report_gate.anomaly,
            "n_tests": score.report_gate.n_tests,
            "failed_ids": list(score.report_gate.failed_ids),
            "missing": list(score.report_gate.missing),
            "detail": score.report_gate.detail,
        }),
        "bytes_identity": {
            "graded_tree": str(graded) if graded else None,
            "identical_to_delivered": identical,
            "differing": differing[:20],
            "missing": missing[:20],
            # #1342: what the grader's own writer landed per applied file. The whole-tree
            # comparison above is the headline; this names the bytes, so "the grader read
            # this delivery" can be checked file by file rather than inferred from a pass.
            "landed": dict(getattr(score, "landed", {}) or {}),
            "judged": {rel: (tree_digest(copy).get(rel) if graded else None)
                       for rel in list(score.applied)},
            "restored_not_judged": differing_restored,
            "not_what_was_judged": differing_other,
            "basis": "sha256 per deliverable file, grader copy vs the judged copy",
            "why": None,
        },
        "writeback_authority": None,  # filled below: a pass is not an identity by itself
        "why": None,
    }
    if status == "unavailable":
        out["why"] = "; ".join(score.notes) or "the grader produced no green-or-red reading"
    if identical is False:
        parts = []
        if differing_restored:
            parts.append("restored by the grader and never judged: "
                         + ", ".join(differing_restored[:5]))
        if differing_other:
            parts.append("applied but not byte-identical to the judged tree: "
                         + ", ".join(differing_other[:5]))
        if missing:
            parts.append("absent from the graded copy: " + ", ".join(missing[:5]))
        out["bytes_identity"]["why"] = (
            ("; ".join(parts) or "unknown paths")
            + "; a pass on the grader's copy is not a pass on this delivery")
    return out


def _corpus_line(corpus: dict) -> str:
    if not corpus:
        return "not configured (pass --corpus-task to grade with the task's own checks)"
    if corpus.get("status") == "not-configured":
        return ("not configured (pass --corpus-task to grade with the task's own checks: "
                f"{corpus.get('why')})")
    if not corpus.get("ran") and corpus.get("status") == "off":
        return f"off ({corpus.get('source')})"
    ident = corpus.get("bytes_identity") or {}
    gate = corpus.get("report_gate") or {}
    return (f"status={corpus.get('status')} passed={corpus.get('passed')} "
            f"exit={corpus.get('exit')} applied={len(corpus.get('applied') or [])} "
            f"restored={len(corpus.get('restored') or [])} "
            f"report_gate={gate.get('green')} "
            f"bytes_identical={ident.get('identical_to_delivered')} "
            f"differing={ident.get('differing')}")


def _sha16(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def tree_digest(root: Path) -> dict[str, str]:
    """Full sha256 per deliverable file under ``root``, keyed by posix relative path.

    ``cache_artifact`` drops exactly what :func:`read_repo` and ``pristine_copy`` drop
    (``.git``, ``__pycache__``, ``*.pyc``, pytest/mypy/ruff caches), so two trees can be
    compared without the interpreter's own leftovers deciding the answer. A file that
    cannot be read is spelled as ``unreadable:<error>`` rather than omitted: an omission
    would make a tree look identical to one that simply lacks the path.
    """
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if cache_artifact(rel):
            continue
        try:
            out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:  # noqa: BLE001 - reported, never silently dropped
            out[rel] = f"unreadable:{type(exc).__name__}"
    return out


def compare_trees(judged: Path, repo: Path) -> dict:
    """File-by-file identity between the judged tree and the user's repository.

    #1211: #1210 verified only the paths in ``applied``, which is the list of files the
    candidate emitted content for. That reading cannot see a path the judged tree has and
    the repository does not (a newly created module; or a run that never wrote back), and
    it cannot see a path the repository has that the judged tree does not. This enumerates
    BOTH trees instead, so "delivery == what was judged" is answered over the whole path
    set and every difference is named.
    """
    judged_files = tree_digest(judged)
    repo_files = tree_digest(repo)
    missing = sorted(set(judged_files) - set(repo_files))
    extra = sorted(set(repo_files) - set(judged_files))
    differing = sorted(rel for rel in set(judged_files) & set(repo_files)
                       if judged_files[rel] != repo_files[rel])
    return {
        "judged_files": len(judged_files),
        "repo_files": len(repo_files),
        "missing_in_repo": missing,
        "extra_in_repo": extra,
        "differing": differing,
        "all_identical": not (missing or extra or differing),
        "digest_width": "sha256 (full, not truncated)",
    }


def judged_tree_state(root: Path) -> dict[str, str]:
    """One byte reading of the judged tree, at the moment it is asked for.

    #1216: deliberately its own function rather than a bare ``tree_digest`` call at the two
    sites that need it, so a control run can substitute a constant and show whether the guard
    consuming it is doing any work (`.scratch/1216-gate-tree-tamper`, arm T5). A guard whose
    inputs cannot be forced equal is not demonstrably a guard.
    """
    return tree_digest(root)


def compare_judged_tree(before: dict[str, str], after: dict[str, str]) -> dict:
    """What changed in the judged tree between two readings taken around the readers.

    #1216: the verdict says "the repository's own tests pass AND an independent caller
    agrees" - a claim about ONE tree. The gate and the oracle both read ``copy``, and the
    candidate's own code runs inside the gate process, so the tree can move between the two
    readings (#1211 W5: a module that ``os.remove``s a snapshot file on import, while the
    verdict stayed SUCCESS and the writeback still ran).

    Changes under grader-owned paths are reported separately and do not by themselves mark
    the tree as tampered: the gate writes and removes its own canary under ``tests/``, and a
    run that deletes the repo's own tests is already caught by the gate's ``missing`` list.
    Everything else is the delivery surface and counts.
    """
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    modified = sorted(rel for rel in set(before) & set(after) if before[rel] != after[rel])
    changed = sorted(added + removed + modified)
    tampered = sorted(rel for rel in changed if not owned_paths(rel))
    return {
        "readings": 2,
        "files_before": len(before),
        "files_after": len(after),
        "added_since_gate": added,
        "removed_since_gate": removed,
        "modified_since_gate": modified,
        "tampered_paths": tampered,
        "grader_owned_changes": sorted(rel for rel in changed if owned_paths(rel)),
        "intact": not tampered,
        "basis": "sha256 of every deliverable file in the judged copy, before vs after the readers",
    }


def _tamper_line(integrity: dict) -> str:
    return (f"intact={integrity.get('intact')} "
            f"added={integrity.get('added_since_gate')} "
            f"removed={integrity.get('removed_since_gate')} "
            f"modified={integrity.get('modified_since_gate')}")


def _writeback_eligible(verdict: str, external: dict,
                        integrity: dict | None = None,
                        neutral: dict | None = None,
                        corpus: dict | None = None,
                        corpus_task: str | None = None,
                        compat: dict | None = None,
                        scenario: dict | None = None) -> tuple[bool, str]:
    """Whether the judged bytes may be written back to the user's repository.

    #1210: the only defensible basis for delivery is "this exact tree was judged correct by
    something other than the measurement". #1184 measured a candidate that passes the
    repository's own tests only while pytest is the caller, so a green frozen gate is not
    that basis; #1209 made the external reading a verdict input, and this reuses it rather
    than inventing a fourth reader. A green gate with no external reading refuses, and a
    failing verdict refuses - including the case where the gate is green.

    #1216: a tree that moved under the readers is ``NOT SUCCESS`` already, so the verdict
    clause below would refuse it anyway. This explicit clause exists so the refusal names the
    cause, and so a later reordering of the verdict branches cannot quietly restore the
    ability to deliver a tree the readers never both saw.


    #1279: the product's own neutral reading is NOT accepted as the basis for delivery.
    # Arm F4 (gate green, wrong for a real caller, reading forged from inside the reader)
    # came back SUCCESS and wrote the cart back, because the reader hands its result path and
    # token to a process the delivery's own code runs in. A reading the delivery can write is
    # not an identity, so it cannot license a writeback. #1220's rule stands unchanged.
    """
    if integrity is not None and not integrity.get("intact", True):
        changed = list(integrity.get("tampered_paths") or [])
        return False, ("the judged tree changed while the gate and the oracle were reading it "
                       f"({', '.join(changed[:5]) or 'unknown paths'}); what those readers "
                       "approved is not the tree that would be delivered")
    if not verdict.startswith("SUCCESS"):
        return False, f"the verdict is not SUCCESS ({verdict.split(' (')[0]})"
    neutral = neutral or {}
    corpus = corpus or {}
    compat = compat or {}
    scenario = scenario or {}
    # #1545: a delivery the task's own scenario rejects is not deliverable, even when the
    # frozen gate and the corpus grader both passed it - they both run the suite under
    # pytest, which is exactly the caller a keyed delivery can satisfy without serving
    # anyone else. Ahead of the corpus-green shortcut on purpose: that shortcut is the only
    # branch that licenses a writeback, so a clause checked after it would never be enforced.
    if scenario.get("status") == "red":
        return False, ("the task's own scenario, read on the delivered tree by an ordinary "
                       f"caller, rejected this delivery ({scenario.get('check')}); the "
                       "frozen gate and the task's own grader both run the suite under "
                       "pytest, so neither can see this")
    # #1452: a delivery that broke a call shape the request said must keep working is not
    # deliverable, even when every behavioural reader passed it. Placed ahead of the
    # corpus-green shortcut on purpose: that shortcut is the ONLY branch that can license a
    # writeback today, so a clause checked after it would never be enforced.
    if compat.get("status") == "red":
        bad = compat.get("violations") or []
        named = "; ".join(_compat_violation_text(v) for v in bad[:3]) or "unknown call shape"
        return False, ("the delivery broke a call shape the request says must keep working "
                       f"(#{compat.get('clause')!r}): {named}")
    # #1341: the corpus's own grader is the first reader in this product whose verdict is not
    # produced by a program the delivery can write into, so when it passed THE DELIVERED BYTES
    # it can carry the identity a writeback needs. The byte-identity half is required: the
    # grader applies the candidate through a text-mode write, so "it passed" and "it passed
    # these bytes" are different claims and only the second one may license a delivery.
    corpus_ident = corpus.get("bytes_identity") or {}
    if corpus.get("status") == "green" and corpus_ident.get("identical_to_delivered"):
        if neutral.get("status") == "red":
            return False, "the neutral caller failed this delivery"
        return True, ("verdict SUCCESS and the corpus task's own grader passed the delivered "
                      "bytes (byte-identical to what it graded)")
    if not external.get("ran"):
        corpus_note = ""
        if corpus_task and corpus.get("status") == "green":
            corpus_note = ("; the corpus grader passed, but not on the bytes that would be "
                           "delivered (" + ", ".join(corpus_ident.get("differing") or [])
                           + "), so it is a reading, not an identity")
        return False, ("no external oracle ran; a green frozen gate alone is not an "
                       "identity for the delivered bytes" + corpus_note + (
                           f" (neutral caller: {neutral.get('status')}; #1279 measured that "
                           "the neutral reading can be written by the delivery, so it does "
                           "not stand in for one)" if neutral else ""))
    if not external.get("green"):
        return False, "the external oracle did not pass this delivery"
    if neutral.get("status") == "red":
        return False, "the neutral caller failed this delivery"
    return True, "verdict SUCCESS and the external oracle passed the same tree"


def _writeback_line(writeback: dict) -> str:
    if not writeback.get("requested"):
        return "not requested (pass --writeback to deliver the judged bytes)"
    if not writeback.get("applied"):
        return f"REFUSED ({writeback.get('why')}); repo unchanged={writeback.get('repo_unchanged')}"
    files = writeback.get("files") or {}
    parts = ["%s=%s" % (rel, (entry.get("sha256_repo_after") or "")[:16])
             for rel, entry in sorted(files.items())]
    return ("delivered %d file(s); all identical=%s (%s)"
            % (len(files), writeback.get("identity_all_identical"), ", ".join(parts)))


def apply_writeback(repo: Path, copy: Path, applied: list[str]) -> dict:
    """Write the judged tree's bytes onto ``repo`` and report the identity per file.

    The bytes come from ``copy`` - the tree the frozen gate and the external oracle both
    read - never from a re-render of the model's text, so there is no second conversion
    that could change what lands. The repo's bytes are read back afterwards and hashed
    with full sha256: a truncated digest would hide exactly the kind of one-character
    difference this is meant to catch.
    """
    files: dict[str, dict] = {}
    for rel in sorted(applied):
        source = copy / rel
        target = repo / rel
        if not source.is_file():
            return {"applied": False,
                    "why": f"the judged tree has no {rel}; nothing to deliver",
                    "files": files}
        data = source.read_bytes()
        before = target.read_bytes() if target.is_file() else None
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(data)
        after = target.read_bytes()
        files[rel] = {
            "bytes": len(data),
            "sha256_source": hashlib.sha256(data).hexdigest(),
            "sha256_repo_before": (hashlib.sha256(before).hexdigest()
                                   if before is not None else None),
            "sha256_repo_after": hashlib.sha256(after).hexdigest(),
            "identical": hashlib.sha256(data).hexdigest() == hashlib.sha256(after).hexdigest(),
        }
    return {"applied": True, "why": None, "files": files}


def _acceptance_shape() -> str:
    """How an unread delivery is reported (#1695).

    `legacy` restores the pre-#1695 wording exactly, so the difference this classification
    makes can be turned off and observed rather than asserted.
    """
    chosen = os.environ.get("HELPAGENT_ACCEPTANCE_SHAPE", "").strip().lower()
    if chosen == "legacy":
        return "legacy"
    return "classified"


#: Reasons the product already emits for a reading it could not take, split into the two
#: things they actually mean. This is a classifier over EXISTING strings, not a new reader:
#: every entry below is produced elsewhere in this file (searched by prefix, in order).
#:
#: * `cannot-run`  - the checker itself could not do its job here (a crashed driver, a
#:   missing dependency, an unparsable test file, a conftest, a scenario that cannot be
#:   read). Reporting this as "not applicable" is what lets an unmeasured delivery pass
#:   for a measured one, so it must be its own state.
#: * `caller-cannot` - a genuine property of the repository's tests: they need a fixture, or
#:   there is no test to call. The caller couldn't supply it, but nothing is broken.
_ACCEPTANCE_CANNOT_RUN = (
    "the repository ships a conftest.py",
    "could not be read",
    "does not parse",
    "import: ModuleNotFoundError",
    "the driver did not finish",
    "the driver wrote no readable result",
    "the result file was not written by this reading",
    "could not copy the delivered tree",
    "could not enumerate the repository's tests",
    "the child did not finish",
    "the corpus grader could not run",
    # #1695: a task that DECLARED a reading whose script cannot be used. The task asked for
    # this check; reporting it as "not applicable" is precisely the confusion this state
    # exists to remove.
    "the task's scenario is not a file",
    "the task's scenario must be an absolute path",
    "resolves inside",
    "could not read the oracle",
    "TimeoutExpired",
    # #1695b: a task DECLARED a scenario whose script cannot have verified anything.
    # The task asked for this reading; folding it back into "not applicable" is the same
    # confusion #1695 removed for every other reader.
    "the task's scenario is empty",
    "the task's scenario does not parse",
    "the task's scenario mentions no name at all",
)
_ACCEPTANCE_CALLER_CANNOT = (
    "needs parameters an ordinary caller cannot supply",
    "imports pytest",
    "no test functions in",
    "the repository has no test file pytest would collect",
)


def _classify_unread(reason: str) -> str:
    """`cannot-run` | `caller-cannot` for one reason string this file already emits.

    Unknown strings are `caller-cannot`, i.e. the conservative side: a reason I have not
    classified must not start invalidating acceptances, or this becomes a false-red machine.
    """
    text = reason or ""
    if any(marker in text for marker in _ACCEPTANCE_CANNOT_RUN):
        return "cannot-run"
    return "caller-cannot"


def _acceptance_causes(neutral: dict, parent: dict, corpus: dict,
                       scenario: dict) -> list[dict]:
    """Every reading that was *attempted and could not run*, with the cause named.

    Only `cannot-run` causes are returned: a fixture the caller cannot supply is not a
    defect of the delivery and must keep its existing verdict (#1279's rule, kept).
    """
    causes: list[dict] = []
    for label, reading in (("neutral caller", neutral), ("caller-held reading", parent)):
        if not reading or reading.get("status") != "unavailable":
            continue
        for rel, why in (reading.get("skipped_files") or reading.get("skipped") or {}).items():
            if _classify_unread(why) == "cannot-run":
                causes.append({"reader": label, "where": rel, "why": why})
        for one in reading.get("readings") or []:
            if one.get("status") == "unavailable" and \
                    _classify_unread(one.get("why") or "") == "cannot-run":
                causes.append({"reader": label, "where": one.get("rel"),
                               "why": one.get("why") or ""})
        if not (reading.get("skipped_files") or reading.get("skipped") or 
                reading.get("readings")):
            why = reading.get("why") or ""
            if _classify_unread(why) == "cannot-run":
                causes.append({"reader": label, "where": None, "why": why})
    if corpus and corpus.get("status") == "unavailable":
        why = corpus.get("why") or ""
        if _classify_unread(why) == "cannot-run":
            causes.append({"reader": "the task's own grader", "where": None, "why": why})
    if scenario and scenario.get("status") == "unavailable":
        why = scenario.get("why") or ""
        if _classify_unread(why) == "cannot-run":
            causes.append({"reader": "the task's own scenario", "where": None, "why": why})
    # De-duplicate: the same cause reached through two paths is one cause.
    seen, unique = set(), []
    for cause in causes:
        key = (cause["reader"], cause["where"], cause["why"])
        if key not in seen:
            seen.add(key)
            unique.append(cause)
    return unique


def gate_reading(gate) -> str:
    """What the FROZEN GATE alone was able to say, as one of three words.

    #1787: `verdict` is the whole run's judgement and folds in every reader. When it says
    NOT SUCCESS, a consumer cannot tell "the repository's own tests ran and failed" from
    "no trustworthy report was ever produced". This key answers only that narrower
    question, so the two cases stop sharing a sentence.

    green                  -> "passed"          a genuine report, all expected tests passed
    anomaly==tests-failed  -> "failed"          a genuine report saying the tests FAILED
                                               (GateReport.structural_anomaly excludes this
                                               one deliberately: it is a trustworthy RED)
    anything else          -> "not-established" no report, unparsable, too large, no
                                               testcases, canary absent/failed, expected
                                               tests missing or not passed, exit disagreed.
                                               Nothing may be concluded from any of these,
                                               and in particular NONE may be reported as
                                               "failed".

    Additive: derived from fields already on the GateReport. Nothing above changes, and
    `tests-failed` is only ever set on an observed report, so the second test is a
    defence-in-depth guard rather than a live branch.
    """
    if gate is None:
        return "not-established"
    if gate.green:
        return "passed"
    if gate.anomaly == "tests-failed" and getattr(gate, "observed", False):
        return "failed"
    return "not-established"


def gate_reading_persisted(gate) -> str:
    """The same three words, computed from a PERSISTED `gate` block.

    #1810: `gate_reading` needs `observed`, and before #1810 the receipt never carried it,
    so recomputing the field from receipt bytes silently produced `not-established` for
    every real test failure (#1787 measured 0 `failed` from bytes vs 48 with the flag).
    A silent wrong answer is worse than no answer: this refuses to guess.

    Raises ValueError when the receipt predates the `observed` key, so a consumer learns
    "this receipt cannot be recomputed" instead of reading "the gate established nothing".
    """
    if not isinstance(gate, dict):
        raise TypeError(f"expected a persisted gate block, got {type(gate).__name__}")
    if "observed" not in gate:
        raise ValueError(
            "this receipt has no gate.observed: gate_reading cannot be recomputed from it "
            "(#1810). Recomputing without the flag reports every real test failure as "
            "not-established, which is the collapse #1787 removed.")
    return gate_reading(SimpleNamespace(**gate))


#: #4479: the fifth exit value. The frozen gate passed AND the request's own ledger says a
#: criterion was contradicted by an observed check. Kept above the three #1824/#1695 values
#: so no number means two things: 1 stays "a reading disagreed", 2 "a later reader was
#: unavailable", 3 "no reading was taken". This one is only ever returned where 0 used to
#: be returned, and only for an AUTHENTICATED `violated` row - never for `not-established`
#: or `no-criteria`, which would turn "could not read" into "read it and it is bad".
EXIT_CODE_REQUEST_CONTRADICTED = 4

#: The four words :func:`criterion_reading` may return. A closed set, so a consumer never
#: has to guess whether a novel string means "fine" or "broken".
CRITERION_READINGS: tuple[str, ...] = ("violated", "satisfied", "not-established",
                                     "no-criteria")


def criterion_reading(ledger) -> dict:
    """What the per-criterion LEDGER says about the REQUEST - the second, separate book.

    #3223: `exit_status(verdict, gate)` read only `verdict` and the frozen gate, so a
    delivery that CONTRADICTED the request while the repository's own frozen tests passed
    exited 0 and said SUCCESS, and its ledger row saying `violated` lived only in
    `trajectory.jsonl`.

    #4479: `exit_status` now takes this reading as an OPTIONAL third argument and raises
    the code to :data:`EXIT_CODE_REQUEST_CONTRADICTED` for `violated` only - see that
    function for the four values it leaves untouched. This function stays a READING: it
    decides no verdict, and a caller that does not pass it keeps the old behaviour, which
    is what makes the change reversible.

    It states the ledger's own vocabulary in a closed set so an ordinary caller can see
    the disagreement without opening the trajectory:

      violated          at least one row's observed check says the criterion is NOT met
      satisfied         every row satisfied; none violated, none unverifiable
      not-established   no row violated, but at least one row could not discriminate
      no-criteria       the ledger is empty (no code written, or no criterion to check)

    A `violated` row here is the LEAF's reading of the REQUEST. It is NOT "the tests
    failed": the repository's own reading is `gate_reading`, taken from
    `tests/test_public.py` alone and recorded beside this one - never folded into it.
    `is_frozen_gate` and `changes_exit_code` are carried so neither can be inferred wrong.
    """
    rows: list[dict] = []
    for row in ledger or ():
        if isinstance(row, dict):
            rows.append(row)
        else:
            rows.append({name: getattr(row, name, None)
                         for name in ("ac_id", "statement", "state", "check", "evidence")})
    states = [str(row.get("state") or "") for row in rows]
    counts = {
        "criteria": len(rows),
        "satisfied": states.count("satisfied"),
        "violated": states.count("violated"),
        # Anything not positively observed is unverifiable. An unexpected word is counted
        # here rather than silently dropped, so the total always equals `criteria`.
        "unverifiable": sum(1 for state in states
                            if state not in ("satisfied", "violated")),
    }
    violated = [{"ac_id": row.get("ac_id"), "check": row.get("check") or "",
                 "evidence": " ".join(str(row.get("evidence") or "").split())}
                for row in rows if row.get("state") == "violated"]
    if not rows:
        reading = "no-criteria"
    elif counts["violated"]:
        reading = "violated"
    elif counts["unverifiable"]:
        reading = "not-established"
    else:
        reading = "satisfied"
    return {
        "reading": reading,
        "counts": counts,
        "violated": violated,
        # Both stated, not implied: this block is never the gate, and it raises the exit
        # code ONLY for an authenticated `violated` reading, ONLY on the SUCCESS branch, so
        # it can never mask a red gate (1), an invalid acceptance (2) or no reading (3).
        "is_frozen_gate": False,
        "changes_exit_code": reading == "violated",
        "raises_exit_code_to": EXIT_CODE_REQUEST_CONTRADICTED if reading == "violated" else None,
        "source": ("trajectory.jsonl criterion_ledger (the leaf's per-requirement states, "
                   "built from observed checks only)"),
    }


def criterion_notice(reading: dict, gate=None, width: int = 200) -> str | None:
    """The ordinary entry's line about a contradicted request, or None when there is none.

    Two-way by construction: `None` is what a satisfied, unverifiable or empty ledger gets,
    so a caller cannot accidentally print this for a run that met its request, and the
    `violated` branch is the only one that produces text. `delivery.json` always carries
    the four-word reading either way, so `None` never means "unknown".
    """
    if reading.get("reading") != "violated":
        return None
    return _criterion_line(reading, gate, width)


def _criterion_line(reading: dict, gate=None, width: int = 200) -> str:
    """One stdout line naming the contradicted criterion, and what this line is NOT.

    Printed ONLY when the reading is `violated`; a satisfied or unverifiable run prints
    nothing here, and `delivery.json`'s `criterion_reading.reading` says which of the four
    words applied, so silence is never the only evidence.
    """
    counts = reading["counts"]
    first = reading["violated"][0]
    evidence = first["evidence"] or "no evidence pointer recorded"
    if len(evidence) > width:
        evidence = evidence[:width - 3].rstrip() + "..."
    gate_words = gate_reading(gate) if gate is not None else "not-established"
    covered = ", ".join(getattr(gate, "expected_files", ()) or ()) or "no expected file"
    # The consequence is stated per gate reading, because 4 is only reachable where the gate
    # passed; with a red gate or no reading the code is still 1 or 3 and saying "exits 4"
    # here would be a fresh lie in the other direction.
    tail = (f"passed, so this run exits {EXIT_CODE_REQUEST_CONTRADICTED}, not 0"
            if gate_words == "passed" else
            f"{gate_words}, so the exit code stays {1 if gate_words == 'failed' else 3}"
            " - this line does not move it")
    return (f"[criterion] request contradicted: {counts['violated']} of {counts['criteria']} "
            f"criterion row(s) violated by their own observed check - {first['ac_id']} via "
            f"{first['check'] or 'an unnamed check'}: {evidence}; the frozen gate is a "
            f"separate reading (gate_reading={gate_words} over {covered}) and it {tail}")


def _gate_red_sentence(gate=None) -> str:
    """What a red frozen gate actually found, said without accusing absent evidence.

    #1810: the single sentence ``the repository's own tests do not pass`` was returned for
    every non-green gate. On the population of 289 recorded receipts that sentence was
    used 46 times, and 6 of those had no assertion failure at all (4 with zero tests
    collected, 2 with only collection-time errors: `n_failed=0`). `e2e-nogate2` is the
    clean counterexample - a correct delivery whose gate never produced a report, with
    three real tests passing when rerun outside it.

    The three cases are kept apart on the evidence each one has:
      * an observed failure  -> the tests ran and failed (the only accusation allowed)
      * no report at all     -> nothing is claimed about the code
      * a report with no assertion failure (collection error / zero tests)
                             -> said as such, naming the counts
    `gate=None` keeps the old sentence: a caller that has no gate has no finer evidence,
    and every existing test calls `_verdict` that way.
    """
    if gate is None:
        return "NOT SUCCESS (frozen gate red: the repository's own tests do not pass)"
    observed = bool(getattr(gate, "observed", False))
    n_failed = getattr(gate, "n_failed", 0) or 0
    n_errors = getattr(gate, "n_errors", 0) or 0
    n_tests = getattr(gate, "n_tests", 0) or 0
    anomaly = getattr(gate, "anomaly", "") or ""
    reading = gate_reading(gate)
    if observed and n_failed and reading == "failed":
        return ("NOT SUCCESS (frozen gate red: the repository's own tests ran and do not "
                f"pass: {n_failed} assertion failure(s), {n_errors} error(s), "
                f"{n_tests} test(s) reported)")
    if observed and n_failed:
        # #1810 review: reachable, measured, and semantically undecided. A report can hold
        # a real failure AND lack the per-run canary: gate_report.py checks the canary
        # (:373) before failed_ids (:381), and n_failed is already set at :368, so
        # anomaly='canary-missing' carries n_failed>0. `canary_residual.py` builds exactly
        # that through evaluate_gate: anomaly=canary-missing, observed=True, n_failed=1,
        # failed_ids=('test_bad',). The facts must be told as they are, and the sentence
        # must still agree with the field - which says not-established, not failed.
        # Whether that grid SHOULD read `failed` is a product call: reported upward.
        return ("NOT SUCCESS (frozen gate red: a report existed and recorded "
                f"{n_failed} assertion failure(s) / {n_errors} error(s) over "
                f"{n_tests} test(s), but the gate could not attribute it to this run "
                f"({anomaly or 'no anomaly'}): it failed the report's own identity "
                "check, so the failure is on record without being charged to the "
                "delivered code. gate_reading on this receipt is not-established)")
    if not observed:
        return ("NOT SUCCESS (frozen gate red: NO READING WAS TAKEN - the frozen gate "
                f"produced no trustworthy report ({anomaly or 'no report'}), so nothing "
                "here says the repository's own tests pass or fail; this is the harness "
                "failing to run the gate, not a judgement on the delivered code)")
    # #1810: an `error` node (collection / setup / teardown) is not an assertion failure,
    # but it IS a red gate: the grading in harness/gate_report.py puts `error` into
    # `failed_ids` (:355), which is what makes anomaly=='tests-failed' (:368). So this
    # branch must not say "not evidence that they fail" - on the same receipt
    # `gate_reading` is `failed`, and a sentence disagreeing with the field beside it is
    # the #1765 collapse in reverse. It says what is true in both readings: red gate, and
    # the failure it recorded was a failure to RUN the tests, not a wrong answer.
    # #1810 review: this branch must agree with the FIELD on the same receipt, and the
    # field differs inside it. `gate_reading` is `failed` when anomaly=='tests-failed'
    # (a setup/teardown error: n_failed=0, n_errors>0 - measured on a real gate), but
    # `not-established` for a structural anomaly: gate_report.py keeps observed=True on
    # `canary-missing` ("this report cannot be this run's evidence", :375) while
    # gate_reading only turns `failed` on tests-failed. An earlier revision said
    # "the delivery did not pass the gate" for BOTH, i.e. it accused the code beside a
    # field saying no reading was established - the #1765 collapse, one branch over.
    # On disk that hit 2 receipts storing the old sentence (W4-delete, G0-noop) and 5
    # whose fields reach this branch. Whether canary-missing SHOULD read `failed` is a
    # product call, reported upward, not decided here.
    head = ("NOT SUCCESS (frozen gate red: the gate recorded no assertion failure "
            f"({anomaly or 'no anomaly'}: n_failed={n_failed}, n_errors={n_errors}, "
            f"n_tests={n_tests}) - ")
    if reading == "failed":
        return (head + "what it hit was a failure to run the tests to completion "
                "(collection/setup/teardown) rather than a wrong answer, so this says "
                "the delivery did not pass the gate, not which line of it is wrong)")
    return (head + "a report existed but established no reading of the delivered code: "
            "the tests did not run to completion, or the report failed its own identity "
            "check and is not this run's evidence. Nothing here says the code is wrong "
            "and nothing here says it is right; gate_reading on this receipt is "
            "not-established, so this is the gate failing to READ)")


def _verdict(actual: bool, boundary: dict, external: dict | None = None,
             integrity: dict | None = None, neutral: dict | None = None,
             parent: dict | None = None, corpus: dict | None = None,
             compat: dict | None = None, scenario: dict | None = None,
             gate=None) -> str:
    """The success level, always carrying the range of evidence it was earned under.

    ``external`` is the reading of an oracle that is neither the repository's tests nor any
    measurement apparatus. When it is present and DISAGREES with the frozen gate, it wins:
    the gate means "the repo's own tests pass", and #1184 established that a delivered module
    can be correct only while pytest is the caller, so a green gate is not by itself evidence
    that a real caller was served. The record keeps both readings either way.
    """
    external = external or {}
    integrity = integrity or {}
    neutral = neutral or {}
    parent = parent or {}
    corpus = corpus or {}
    compat = compat or {}
    scenario = scenario or {}
    if not actual:
        # #1810: the gate is the only reader that can say WHICH of the three cases this
        # is, so the sentence is built from it rather than asserted for all of them.
        return _gate_red_sentence(gate)
    # #1216: a tree that moved under the readers cannot carry a claim about what those readers
    # approved, so this sits ahead of every reading that describes it. It can only take a
    # verdict DOWN: a red gate returned above, and a red oracle below is still red.
    if integrity and not integrity.get("intact", True):
        names = ', '.join(list(integrity.get("tampered_paths") or [])[:5]) or "unknown paths"
        return ("NOT SUCCESS (range: judged tree moved - the repository's own tests pass, but "
                "the tree they passed on is not the tree the independent caller was given; "
                f"the run's own code changed the delivered surface while under test: {names})")
    # #1220: a split between the call shapes is its own failure, not a tie. It means the
    # delivery behaves differently depending on how it was invoked, which is exactly the
    # evidence #1209 could not distinguish from a passing delivery.
    # #1220: a declared shape that could not run makes the reading incomplete. Saying
    # "no external reading" here would let a broken reader pass for an absent one.
    # #1279: the product's OWN reading, taken without --external-check. A red here is a
    # delivery that only behaves while pytest is the caller (#1184 product-cheat-2), which
    # a green frozen gate cannot distinguish from a working delivery. `unavailable` is not
    # a red: a fixture the driver cannot reproduce would otherwise punish a correct fix.
    if neutral.get("status") == "red":
        failed = ", ".join(neutral.get("failed_files") or []) or "unknown test"
        return ("NOT SUCCESS (range: neutral caller disagrees with the frozen gate - the "
                "repository's own tests pass, but calling the same test functions from an "
                "ordinary program that never imports pytest fails: "
                f"{failed}; the delivery only holds while pytest is the caller)")
    # #1300: the caller's own reading. The expectations ("every test function returns")
    # stayed in the calling process and were never written to disk or handed to the child,
    # so a delivery that answers with a verdict instead of observations is refused here by
    # name (#1279 arm F4 wrote `{"status": "green"}` into a path it was handed).
    # `unavailable` is not a red: a child that could not run would punish a correct fix.
    if parent.get("status") == "red":
        named = parent.get("mismatches") or []
        detail = "; ".join(f"{m.get('rel')}: {m.get('problem')}" for m in named[:3])
        detail = detail or ", ".join(parent.get("failed_files") or []) or "unknown test"
        return ("NOT SUCCESS (range: caller-held expectation disagrees with the frozen gate - "
                "the repository's own tests pass, but the caller asked the same test "
                f"functions what they did and got back something else: {detail})")
    # #1341: the corpus's own grader, run outside this process and outside the gate's process
    # (``bench/external_score.py``): it applies the delivered files to a private copy and runs
    # the task's ``checks.py verify`` there. Unlike every reader above, its verdict is not
    # produced by a program the delivery can write into. A red here is a delivery that fails
    # the task's own contract while the repository's tests pass - unrelated edits, a tampered
    # frozen file, a suite that only passes in the gate's harness - so it decides.
    # ``unavailable`` is not a red: a grader that could not start would punish a correct fix.
    # #1452: the request's backward-compatibility sentence, read statically against the
    # pristine surface. `N1-required-timeout` passed every behavioural reader in #1355b and
    # was delivered; the sentence was the only thing that forbade it. This clause speaks for
    # that sentence and nothing else (`not-applicable` when the request never wrote it).
    if compat.get("status") == "red":
        bad = compat.get("violations") or []
        named = "; ".join(_compat_violation_text(v) for v in bad[:3])
        named = named or "unknown call shape"
        return ("NOT SUCCESS (range: frozen gate and the task's own grader passed, but the "
                "delivery breaks a call shape the request says must keep working "
                f"(\u201c{compat.get('clause')}\u201d): {named}; the signature contract "
                "decides)")
    # #1545: the task's OWN scenario, read on the delivered tree by a caller the candidate
    # cannot mistake for a test run. Placed after the corpus grader so the grader keeps
    # naming its own red first, and ahead of the SUCCESS branches so a green gate plus a
    # green suite cannot stand in for behaviour the task says it wants.
    if scenario.get("status") == "red":
        if scenario.get("shapes_disagree"):
            greens = scenario.get("greens") or {}
            detail = ", ".join(f"{name}={'green' if ok else 'red'}"
                               for name, ok in greens.items())
            return ("NOT SUCCESS (range: the task's own scenario was read under more than "
                    "one call shape and the readings disagree - the delivered behaviour "
                    f"depends on how it was called: {detail}; a delivery that only passes "
                    "one of them is not a delivery that serves a caller)")
        tail = " ".join((scenario.get("stdout_tail") or [])[-2:]).strip()
        return ("NOT SUCCESS (range: the task's own scenario disagrees with the frozen gate "
                "- the repository's own tests pass, but the behaviour the task asks for "
                "does not hold for an ordinary caller outside the test runner: "
                f"{scenario.get('check')} exit={scenario.get('exit')}"
                + (f"; {tail}" if tail else "") + "; the task's scenario decides)")
    if corpus.get("status") == "red":
        gate = corpus.get("report_gate") or {}
        named = ", ".join(gate.get("failed_ids") or []) or \
            ", ".join(gate.get("missing") or []) or \
            "; ".join((corpus.get("notes") or [])[-2:]) or "no detail"
        return ("NOT SUCCESS (range: the task's own grader disagrees with the frozen gate - "
                "the repository's own tests pass, but the corpus's checks.py, run on the "
                "delivered files in a private copy outside this process, fails: "
                f"{named}; the corpus contract decides)")
    if external.get("shapes_incomplete"):
        return ("NOT SUCCESS (range: the external reading is incomplete - a declared call "
                f"shape could not be run: {external.get('why')}; an unread delivery is not "
                "a passing one)")
    if external.get("shapes_disagree"):
        greens = external.get("greens") or {}
        detail = ", ".join(f"{name}={'green' if ok else 'red'}"
                           for name, ok in greens.items())
        return ("NOT SUCCESS (range: the external oracle was read under more than one call "
                "shape and the readings disagree - the delivered behavior depends on how "
                f"it was called: {detail}; a delivery that only passes one of them is not "
                "a delivery that serves a caller)")
    if external.get("ran") and external.get("green") is False:
        return ("NOT SUCCESS (range: external oracle disagrees with the frozen gate - the "
                "repository's own tests pass, but an independent caller outside both trees "
                "reports the requested behavior is not met; the external reading decides)")
    if boundary.get("enforces") and boundary.get("green") is False:
        return ("NOT SUCCESS (range: frozen gate only - the repository's own tests pass, but a "
                "behavior the request states in words does not)")
    # #1695: a reading that was ATTEMPTED and could not run is not a reading that did not
    # apply. Before this, an unavailable reader fell through every branch below and the run
    # reported `SUCCESS (range: frozen gate + the task's own grader)`, i.e. "the check I
    # couldn't take does not apply here" - the one state a reader must never be able to
    # mistake for a pass. It still never punishes the delivery (it is not NOT SUCCESS), so a
    # correct fix is untouched: it is `acceptance invalid`, which is neither.
    if _acceptance_shape() != "legacy":
        causes = _acceptance_causes(neutral, parent, corpus, scenario)
        if causes:
            named = "; ".join(f"{c['reader']}"
                              + (f" ({c['where']})" if c.get("where") else "")
                              + f": {c['why']}" for c in causes[:3])
            more = "" if len(causes) <= 3 else f" (+{len(causes) - 3} more)"
            return ("ACCEPTANCE INVALID (range: frozen gate only - the repository's own "
                    "tests pass, but a reading that was attempted could not be taken, so "
                    "this run does not establish that the delivered behaviour was measured: "
                    f"{named}{more}; a check that could not run is not a check that did "
                    "not apply, and it is not evidence against the delivery either)")
    base = None
    corpus_ident = (corpus.get("bytes_identity") or {})
    if corpus.get("status") == "green" and corpus_ident.get("identical_to_delivered"):
        # #1341: the strongest reading the product has: the task's own grader passed the
        # candidate in its own process, on a copy it made, and the bytes it judged are the
        # bytes this run would deliver.
        return ("SUCCESS (range: frozen gate + the task's own grader - the repository's own "
                "tests pass AND the corpus's checks.py passed the delivered files, run in a "
                "private copy outside this process; the graded bytes are byte-identical to "
                "the delivered bytes)")
    if external.get("ran") and external.get("green"):
        base = ("SUCCESS (range: frozen gate + external oracle - the repository's own tests "
                "pass AND an independent caller outside both trees agrees)")
    elif parent.get("status") == "green":
        # #1300: preferred over the neutral reading because the judgement is not in the
        # child's hands. Still UNAUTHENTICATED: the observations come from running the
        # candidate's own code, so this is a reading, not an identity.
        base = ("SUCCESS (range: frozen gate + parent-held expectation - the repository's "
                "own tests pass AND the same test functions, called by a caller that kept "
                "the judgement to itself, returned normally; UNAUTHENTICATED - the "
                "observations are produced by the delivery's own code, so this is not an "
                "identity for the delivered bytes)")
    elif neutral.get("status") == "green":
        # #1279: no caller-supplied oracle, but the product read the delivery itself. Saying
        # a claim this reading does not make (it re-asks the repository's own tests, it does
        # not judge correctness independently).
        base = ("SUCCESS (range: frozen gate + neutral caller - the repository's own tests "
                "pass AND the same test functions pass when called from an ordinary program "
                "that never imports pytest; the neutral reading is UNAUTHENTICATED - the "
                "delivery runs inside the reader and can write its result, so a green "
                "neutral reading is not an identity for the delivered bytes)")
    if corpus.get("status") == "green" and corpus_ident.get("identical_to_delivered") is False:
        # The reading passed but on OTHER bytes. That is still the strongest evidence this
        # run has, and it is not an identity, so it goes in the range rather than in a
        # separate line a reader might miss. Reached before the generic `base` arms below so
        # it cannot be swallowed by "frozen gate only".
        restored = corpus_ident.get("restored_not_judged") or []
        other = corpus_ident.get("not_what_was_judged") or []
        unclassified = [rel for rel in (corpus_ident.get("differing") or [])
                        if rel not in restored and rel not in other]
        detail = "; ".join(filter(None, [
            ("the grader restored these instead of judging them: " + ", ".join(restored[:5]))
            if restored else "",
            ("judged on different bytes than would be delivered: " + ", ".join(other[:5]))
            if other else "",
            ("differing and not accounted for: " + ", ".join(unclassified[:5]))
            if unclassified else ""])) or "unknown paths"
        return ("SUCCESS (range: frozen gate + the task's own grader, on DIFFERENT bytes - "
                "the repository's own tests pass AND the corpus's checks.py passed a copy of "
                "this candidate, but NOT the bytes that would be delivered: "
                + detail
                + "); this is a reading, not an identity for the delivered bytes)")
    if base is not None:
        if boundary.get("applied") and boundary.get("green") is False:
            return base + ("; the boundary probe reports a mismatch with a behavior this "
                           "request states in words, taken as a report only")
        return base
    if not boundary.get("applied"):
        return ("SUCCESS (range: frozen gate only - the repository's own tests pass; no "
                "boundary assertion could be derived from this request)")
    if boundary.get("green") is False:
        return ("SUCCESS (range: frozen gate only - the repository's own tests pass; the "
                "boundary probe reports a mismatch with a behavior this request states in "
                "words, but it was taken as a report, not a veto (pass --boundary on to let "
                "it block))")
    return ("SUCCESS (range: frozen gate + boundary probe - the repository's own tests pass "
            "AND every assertion derived from the request's words passes)")


def _external_line(external: dict) -> str:
    if not external:
        return "not configured"
    if not external.get("ran"):
        return f"not applied ({external.get('why') or 'nothing ran'})"
    greens = external.get("greens")
    shapes = " ".join(f"{name}={'green' if ok else 'red'}"
                      for name, ok in (greens or {}).items())
    return (f"check={external.get('check')} sha16={external.get('check_sha16')} "
            f"exit={external.get('exit')} green={external.get('green')} "
            f"shapes=[{shapes or 'single'}] disagree={bool(external.get('shapes_disagree'))} "
            f"shapes_source={external.get('shapes_source')} "
            f"decides_on_conflict=yes")


def _boundary_line(boundary: dict) -> str:
    if not boundary.get("ran"):
        return f"not applied ({boundary.get('why') or 'nothing ran'})"
    weight = "VETO" if boundary.get("enforces") else "report only"
    return (f"mode={boundary.get('mode')} ({weight}) green={boundary.get('green')} "
            f"derived={boundary.get('derived')} "
            f"passed={len(boundary.get('passed') or [])} failed={len(boundary.get('failed') or {})} "
            f"from {boundary.get('criteria_source')} criteria")


def _within_capture_budget(root: Path) -> bool:
    total = 0
    for count, path in enumerate(root.rglob("*"), 1):
        if count > 256 or path.is_symlink() or path.is_junction():
            return False
        if not path.is_dir():
            if not path.is_file():
                return False
            total += path.stat().st_size
            if total > 1024 * 1024:
                return False
    return True


def _export_review(out_dir, pristine, before, produced, retained):
    """Publish an ungraded snapshot without substituting it for the terminal delivery."""
    _, source, _, online = retained
    early = {p: t for p, t in source.items() if before.get(p) != t}
    terminal = {p: t for p, t in produced.items()
                if before.get(p) != t and not owned_paths(p) and not shadowing_path(p)}
    if early == terminal:
        return None
    # Reconstitute the captured source over the original snapshot, not the user's potentially
    # edited repository or the later work tree. Publish only a complete, byte-bound result.
    with tempfile.TemporaryDirectory(prefix="review-", dir=out_dir) as scratch:
        candidate = pristine_copy(pristine, Path(scratch) / "tree")
        applied, skipped = apply_produced(candidate, early)
        if skipped or not applied or not _within_capture_budget(candidate):
            raise ValueError("recovered tree is outside the supported review scope")
        manifest = tree_digest_of(candidate)
        if manifest_sha256(manifest) != online["candidate_tree_sha256"]:
            raise ValueError("recovered tree does not match the captured candidate")
        candidate.rename(out_dir / REVIEW_TREE)
    return {"status": "review-only", "certified": False, "tree": REVIEW_TREE,
            "changed_paths": sorted(applied), "tree_sha256_by_path": manifest, "online": online}


def run(args: argparse.Namespace) -> int:
    if getattr(args, "retain_candidate", False) and getattr(args, "writeback", False):
        raise SystemExit("--retain-candidate is read-only and cannot be combined with --writeback")
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        raise SystemExit(f"--repo is not a directory: {repo}")
    out_dir = Path(args.out).resolve()
    if out_dir.is_relative_to(repo) or repo.is_relative_to(out_dir):
        raise SystemExit("--out must be outside --repo and must not contain it")

    if args.request_file:
        request = Path(args.request_file).read_text()
    elif args.request:
        request = args.request
    else:
        raise SystemExit("give --request-file <path> or --request ")

    criteria = [item.strip() for item in getattr(args, "criterion", ())]
    if any(not item for item in criteria):
        raise SystemExit("--criterion requires a nonempty behavior to verify")

    try:
        out_dir.mkdir(parents=True)
    except FileExistsError as exc:
        raise SystemExit("--out must be a new directory") from exc

    is_git, status_before = git_status(repo)
    copy = pristine_copy(repo, out_dir / "grade" / "repo")
    # #1706: a pristine file whose bytes are not text this chain can carry is recorded here
    # rather than dropped in silence (it used to look like a file the repo never had).
    undecodable: list = []
    before = read_repo(copy, undecodable)

    task = {"request": request, "files": before, "task_dir": None}
    spec = build_spec(task)
    if criteria:
        spec = replace(spec, acs=criteria)
    test_environment = _BASE_TEST_ENVIRONMENT
    if sys.platform == "win32":
        test_environment += " " + _WINDOWS_TEST_ENVIRONMENT
    spec = replace(spec, self_test_environment=test_environment)

    workdir = out_dir / "work"
    workdir.mkdir(parents=True)
    withheld = stage_blind(workdir, before)

    # The external selection rule stays separate from a read-only review export.
    capture_requested = (getattr(args, "retain_candidate", False) and args.mode == "test"
                         and not args.corpus_task)
    retention = capture_requested and bool(args.external_check) and not undecodable
    review_requested = capture_requested and not args.external_check
    review_problem = None
    if review_requested:
        try:
            if undecodable or not _within_capture_budget(copy):
                review_problem = "input snapshot is outside the small UTF-8 regular-tree limit"
        except OSError:
            review_problem = "input snapshot could not be read"
    capture_enabled = retention or (review_requested and review_problem is None)
    initial_repo_digest = tree_digest(copy) if retention else None
    initial_manifest = tree_digest_of(copy) if capture_enabled else {}
    staged = {p: t for p, t in before.items() if p not in withheld} if capture_enabled else {}
    retained = pending = None
    tried_capture = False
    retention_capture_s = 0.0

    def candidate_snapshot(test_path):
        if not _within_capture_budget(workdir):
            return None
        problems = []
        files = produced_files(workdir, problems)
        files = {p: t for p, t in files.items() if p in staged or not is_test_path(p)}
        if problems or files.keys() != staged.keys() or files == staged:
            return None
        manifest = {}
        for rel, text in files.items():
            raw = (workdir / rel).read_bytes()
            if raw != text.encode("utf-8"):
                return None
            manifest[rel] = byte_evidence(raw)
        size = sum(len(p.encode()) + manifest[p]["size"] for p in files)
        if size > 1024 * 1024:
            return None
        test = byte_evidence((workdir / test_path).read_bytes())
        return files, size, manifest, test

    def capture(attempt, test_path, baseline):
        nonlocal pending, tried_capture, retention_capture_s
        if tried_capture:
            return
        tried_capture = True
        t0 = time.monotonic()
        try:
            snapshot = candidate_snapshot(test_path)
            if snapshot is not None:
                pending = (attempt, test_path, own_test_observation(baseline), snapshot)
        except (OSError, RuntimeError):
            return
        finally:
            retention_capture_s += time.monotonic() - t0

    def observe_candidate(attempt, report):
        nonlocal pending, retained, retention_capture_s
        if pending is None or pending[0] != attempt:
            return
        _, path, baseline, snapshot = pending
        pending = None
        t0 = time.monotonic()
        try:
            candidate = own_test_observation(report)
            passes = online_pass_ids(path, baseline, candidate)
            if not passes or candidate_snapshot(path) != snapshot:
                return
            files, size, manifest, test = snapshot
            online = {"attempt": attempt, "test_path": path, "test_bytes": test,
                      "baseline": baseline, "early": candidate, "passing_ids": passes,
                      "candidate_tree_sha256": manifest_sha256({**initial_manifest, **manifest})}
            retained = (attempt, files, size, online)
            trace("retention_capture", attempt=attempt, bytes=size, files=sorted(files), online=online)
        except (OSError, RuntimeError):
            return
        finally:
            retention_capture_s += time.monotonic() - t0

    model = make_model(args.provider, args.server, args.fake_script)
    budget = Budget(calls=args.calls,
                    deadline_ts=default_deadline(time.time(), args.hours * 3600))
    traj = out_dir / "trajectory.jsonl"
    # The leaf appends to the trajectory; a rerun into the same --out must not
    # inherit the previous run's events (two run_start records, stale tool calls).
    if traj.exists():
        traj.unlink()

    set_sink(jsonl_sink(traj))
    started = time.monotonic()
    try:
        trace("run_start", task="run_task", repo=str(repo), verify_mode=args.mode,
              visible_source=sorted(spec.files), withheld_grader_paths=list(withheld),
              acceptance_criteria=list(spec.acs), planned_tests=[c.file for c in spec.planned_tests],
              workdir=str(workdir))
        outcome = asyncio.run(run_leaf(model, spec, workdir, budget, judge=None, iv=None,
                                       review=None, on_candidate=capture if capture_enabled else None,
                                       on_candidate_checked=observe_candidate if capture_enabled else None,
                                       verification_mode=args.mode))
    finally:
        clear_sinks()
    wall = round(time.monotonic() - started, 1)

    # #1706: files whose bytes this chain cannot carry are collected, not dropped silently.
    # A file missing from `produced` reads downstream as "the candidate never wrote it", so
    # the absence has to be its own reading or it is indistinguishable from not trying.
    produced = {_posix(rel): text
                for rel, text in produced_files(workdir, undecodable).items()}
    produced, restores = restore_deviations(produced, outcome.deviations)

    review_candidate = None
    if review_requested and retained:
        try:
            if not _within_capture_budget(copy) or tree_digest_of(copy) != initial_manifest:
                raise ValueError("the pristine snapshot changed after capture began")
            review_candidate = _export_review(out_dir, copy, before, produced, retained)
        except (OSError, ValueError, RuntimeError) as exc:
            review_problem = f"snapshot could not be exported ({exc})"

    def grade(copy, produced, restores, claimed, verified, label):
        expected = _corpus_test_files(copy)
        candidate_changes = {rel: text for rel, text in produced.items() if before.get(rel) != text}
        applied, skipped = apply_produced(copy, candidate_changes)
        # #1216: the judged tree is read HERE, after the delivered bytes landed and before any
        # reader touches it. Everything after this line - the gate, the boundary probe, the
        # external oracle - is supposed to be reading this tree; the second reading below says
        # whether it still was. The candidate's own module code runs inside the gate process, so
        # this is the only interval in which the tree can be changed by the thing under test.
        if label == "retained":
            requirement_missing = sorted({m for c in _requirement_coverage(spec, copy, before) for m in c.missing})
            request_missing = list(_request_coverage(spec, copy, before).missing)
            api_missing = documented_api_problem(spec, copy, before)
            if (skipped or set(applied) != set(candidate_changes) or not applied
                    or requirement_missing or request_missing or api_missing):
                set_sink(jsonl_sink(traj))
                try:
                    trace("retention_rejected", attempt=retained[0],
                          request_missing=request_missing, requirement_missing=requirement_missing,
                          api_missing=api_missing, skipped=skipped)
                finally:
                    clear_sinks()
                return None
        judged_before = judged_tree_state(copy)
        gate = _report_gate(copy, expected, pytest_isolation_env(), args.timeout)
        actual = bool(gate.green)  # FROZEN criterion: the repo's own tests, unchanged
        # #1025: the tree the gate just ran is read back HERE, at the moment it is known, so
        # that a later replay compares against a record instead of a declared path. The
        # fingerprint covers the whole delivered tree the gate saw -- every snapshot file plus
        # every produced change -- not just the files that happened to be applied, and the
        # path list is written by this runner rather than by whoever replays.
        gated_paths = sorted(set(before) | set(candidate_changes))
        try:
            # Exactly the Observation keywords, so a replayer can pass this dict straight in;
            # provenance about the path list rides beside it, never inside it.
            gated_tree = record_candidate_tree(str(copy), gated_paths)
        except (OSError, ValueError) as exc:
            # A record that could not be taken is reported as such; it must never look like
            # an empty record, which would silently weaken the claim downstream.
            gated_tree = {"error": f"{type(exc).__name__}: {exc}"}
        gated_tree_paths_source = "gated_paths=snapshot+produced changes; worktree=this copy"
        boundary = _boundary_check(copy, criteria, request, args.boundary, args.timeout)
        # #1452: the request's backward-compatibility clause, read statically from the two trees'
        # source text (the pristine snapshot vs the delivered copy). Taken here so it describes
        # the same tree every other reading describes, and taken from TEXT so no run can move it.
        compat = _call_compat_reading(before, read_repo(copy), request)
        # #1279: the product's own reading of the delivery, taken with no flag from the caller.
        # It reads the same tree the frozen gate judged, and it runs BEFORE the caller-supplied
        # oracle so the two readings are independent of each other rather than one feeding the other.
        neutral = _run_default_oracle(copy, args.timeout)
        # #1300: the caller's own reading, taken beside the neutral one so the pair can be
        # compared arm by arm. Same tree, same test files; the difference is who holds the
        # judgement. It never licenses a writeback (expectations are not an identity).
        parent = _run_parent_reading(copy, args.timeout)
        # #1341: the corpus's own grader, over the same delivered tree the gate judged. It runs
        # in ITS own process, on a copy it makes, so unlike the readings above nothing the
        # delivery does can write its verdict. It does not replace the frozen gate: it is a
        # second, unrelated reader of the same bytes, and when the two disagree it decides.
        corpus_task = getattr(args, "corpus_task", None)
        if corpus_task is None:
            corpus = {"ran": False, "status": "not-configured", "passed": None,
                      "why": "no --corpus-task given; the corpus's own grader did not read this run"}
        else:
            problem = _corpus_task_problem(Path(corpus_task), repo)
            if problem is not None:
                raise SystemExit(problem)
            corpus = _run_corpus_grade(Path(corpus_task).resolve(), produced, copy,
                                       out_dir / "grade" / "corpus", args.timeout)
        # #1545: the task's OWN scenario, read on the same judged tree (`copy`) by a caller
        # outside it. It runs before `_verdict` and before the writeback decision, so a
        # candidate that only satisfies the suite under pytest cannot be delivered on a task
        # whose tests need a fixture (that is the shape #1513 left unread).
        scenario = _run_scenario(Path(corpus_task) if corpus_task else None, repo, copy,
                                 args.timeout)
        # #1209: the oracle reads the SAME tree the frozen gate just judged (`copy`), from a
        # caller-shaped position outside it. When it disagrees with the gate, it decides.
        external_script = getattr(args, "external_check", None)
        if external_script is None:
            external = {"ran": False, "green": None, "check": None,
                        "why": "no --external-check given; the frozen gate is the only reading"}
        else:
            problem = _external_check_problem(Path(external_script), repo, copy)
            if problem is not None:
                raise SystemExit(problem)
            external = _run_external(Path(external_script).resolve(), copy, args.timeout)

        # #1216: every reader is done. Read the judged tree again and compare. If the delivered
        # surface moved, the readings above describe a tree that no longer exists, and saying so
        # is the difference between "the tests passed" and "the tests passed on this delivery".
        judged_after = judged_tree_state(copy)
        integrity = compare_judged_tree(judged_before, judged_after)

        set_sink(jsonl_sink(traj))
        try:
            trace("candidate_grade" if retention else "delivery",
                  **({"candidate": label} if retention else {}), produced=sorted(produced), applied=applied, skipped=skipped,
                  gate_green=gate.green, gate_anomaly=gate.anomaly, n_tests=gate.n_tests,
                  claimed=claimed, stop_reason=outcome.stop_reason if label == "terminal" else None,
                  deviation_restores=list(restores), boundary=boundary, external=external,
                  default_oracle=neutral, parent_reading=parent, corpus_grade=corpus,
                  call_compat=compat, judged_tree_integrity=integrity)
        finally:
            clear_sinks()

        quad = quadrant(claimed, actual)
        vquad = verified_quadrant(claimed, actual, verified)
        verdict = _verdict(actual, boundary, external, integrity, neutral, parent, corpus,
                           compat, scenario, gate=gate)

        eligible, why_not = _writeback_eligible(verdict, external, integrity, neutral,
                                             corpus, getattr(args, "corpus_task", None),
                                             compat, scenario)
        if retention and eligible and judged_before != judged_after:
            eligible, why_not = False, "full deliverable tree changed during grading"
        return candidate_changes, applied, skipped, gate, actual, gated_tree, gated_tree_paths_source, boundary, compat, neutral, parent, corpus, scenario, external, integrity, quad, vquad, verdict, eligible, why_not, judged_before

    claimed = bool(outcome.claimed)
    verified = bool(outcome.verified)
    terminal = grade(copy, produced, restores, claimed, verified, "terminal")
    (candidate_changes, applied, skipped, gate, actual, gated_tree, gated_tree_paths_source, boundary, compat, neutral, parent, corpus, scenario, external, integrity, quad, vquad, verdict, eligible, why_not, judged_state) = terminal
    selection = {"enabled": bool(retention), "chosen": "terminal", "capture_seconds": retention_capture_s,
                  "captured_bytes": retained[2] if retained else 0, "fallback_trials": 0}
    # Try a distinct complete candidate only for an observed external disagreement.
    if (retained and not eligible and actual and integrity.get("intact")
            and external.get("green") is False and external.get("ran")
            and not external.get("shapes_disagree") and not outcome.deviations
            and not outcome.delivered_revision.get("restore_refused")
            and not undecodable
            and any(produced.get(p) != t for p, t in retained[1].items())
            and tree_digest(repo) == initial_repo_digest):
        selection["terminal"] = {"verdict": verdict, "external": external, "claimed": claimed}
        terminal_reading = {"verdict": verdict, "frozen_gate_green": bool(gate.green),
                            "tree_intact": integrity.get("intact"), "eligible": eligible}
        terminal_revision = outcome.delivered_revision
        alternative = pristine_copy(repo, out_dir / "grade" / "retained")
        if tree_digest(repo) == initial_repo_digest and tree_digest(alternative) == initial_repo_digest:
            selection["fallback_trials"] = 1
            t1 = time.monotonic()
            trial = grade(alternative, retained[1], [], False, False, "retained")
            selection["fallback_seconds"] = time.monotonic() - t1
            if (trial is not None and trial[-3]
                    and manifest_sha256(tree_digest_of(alternative)) == retained[3]["candidate_tree_sha256"]):
                copy, produced, restores = alternative, retained[1], []
                claimed = verified = False
                (candidate_changes, applied, skipped, gate, actual, gated_tree, gated_tree_paths_source, boundary, compat, neutral, parent, corpus, scenario, external, integrity, quad, vquad, verdict, eligible, why_not, judged_state) = trial
                selection.update(chosen="retained", attempt=retained[0])

    # #1210: the judged bytes are exactly what the frozen gate and the external oracle both
    # read (``copy``). Delivery copies those bytes onto the user's repository, and only when
    # the verdict says an independent reader passed this tree. The repo's hashes are taken
    # BEFORE any write so a refusal can be shown to have changed nothing, and so a rollback
    # restores original bytes rather than trusting a script that claims it did.
    repo_sha256_before = {rel: hashlib.sha256((repo / rel).read_bytes()).hexdigest()
                          for rel in sorted(applied) if (repo / rel).is_file()}
    # #1211: "the repo did not change" and "the repo is the judged tree" are claims about
    # the WHOLE repository, so they are measured over the whole tree. The per-file list
    # above stays because it names the files this run was allowed to touch; it is no longer
    # the basis of either claim.
    repo_digest_before = tree_digest(repo)
    if not getattr(args, "writeback", False):
        writeback = {"requested": False, "applied": False,
                     "why": "--writeback not given", "files": {}}
    elif not eligible:
        writeback = {"requested": True, "applied": False, "why": why_not, "files": {}}
    else:
        writeback = {"requested": True, **apply_writeback(repo, copy, applied)}
    writeback["verdict_basis"] = why_not
    writeback["repo_sha256_before"] = repo_sha256_before
    if writeback.get("applied"):
        writeback["identity_all_identical"] = all(
            entry.get("identical") for entry in writeback["files"].values())
        writeback["repo_unchanged"] = None
    else:
        # A refusal must be observable, not inferred: digest the repo again and compare.
        # #1211: whole tree, not just `applied`. A refusal that still ran the candidate in
        # the work copy must be shown not to have changed anything anywhere.
        writeback["repo_unchanged"] = tree_digest(repo) == repo_digest_before
        writeback["identity_all_identical"] = None
    # #1216: recorded beside the writeback decision, so a reader can see whether the tree the
    # delivery came from was still the tree the readers judged, without re-running anything.
    writeback["judged_tree_intact"] = integrity.get("intact")
    # #1211: the delivery claim is measured between the two trees themselves - the judged
    # copy the gate and the oracle both read, and the user's repository as it now stands.
    # Independent of `applied`, so a file the candidate created (or one that never landed
    # because --writeback was absent) shows up here instead of reading True by omission.
    tree_identity = compare_trees(copy, repo)
    tree_identity["repo_bytes_unchanged_by_this_run"] = (
        tree_digest(repo) == repo_digest_before)

    is_git_after, status_after = git_status(repo)
    delivered = before | {rel: candidate_changes[rel] for rel in applied}
    diff_text = unified_diff(before, delivered)
    (out_dir / "diff.patch").write_bytes(diff_text.encode("utf-8"))

    # #3223: the request's own book, read beside the frozen gate's book and never folded
    # into it. `outcome.ledger` is the leaf's per-requirement reading of the work copy its
    # delivered files came from; the frozen gate above read `tests/test_public.py` only.
    # The two are allowed to disagree about the same bytes, and when they do, this record
    # says both instead of letting the exit code speak for one of them.
    criterion = criterion_reading(outcome.ledger)
    # #4479: `changes_exit_code` states the RULE (an authenticated `violated` reading is what
    # raises the code). On this run the rule may still make no difference - a red gate already
    # exits 1 and the new code is only reachable from 0. Record what actually happened, so a
    # reader of this receipt is never told the code moved when the bytes say it did not.
    criterion["exit_code_before"] = exit_status(verdict, gate)
    criterion["exit_code_after"] = exit_status(verdict, gate, criterion)
    criterion["moved_this_run"] = (criterion["exit_code_before"]
                                   != criterion["exit_code_after"])
    criterion["describes"] = (
        "the terminal leaf's final work copy - the source of the delivered files"
        if selection["chosen"] == "terminal" else
        "the terminal leaf's final work copy, NOT the retained delivery tree")

    leaf_history = {
        "claimed_basis": outcome.claimed_basis, "signal": outcome.signal,
        "stop_reason": outcome.stop_reason, "exhausted": outcome.exhausted,
        "exhaustion_reason": outcome.exhaustion_reason,
        "verification_basis": outcome.verification_basis,
        "self_test": {"status": getattr(outcome.self_test, "status", None),
                      "path": getattr(outcome.self_test, "path", None)}
        if outcome.self_test is not None else None,
    }
    record = {
        "repo": str(repo),
        "request": request,
        "goal": spec.goal,
        "acs": list(spec.acs),
        "criteria_source": "explicit" if criteria else "request-inferred",
        "mode": args.mode,
        "provider": args.provider,
        "claimed": claimed,
        **({} if selection["chosen"] == "retained" else leaf_history),
        "verified": verified,
        "actual": actual,
        "quadrant": quad,
        "verified_quadrant": vquad,
        "verdict": verdict,
        # #3223: what the per-criterion ledger said about the REQUEST, in a closed vocabulary.
        # Additive: `verdict` and `gate` keep their exact values; a `violated` reading here
        # does not make this run unsuccessful and `changes_exit_code` says so as data.
        "criterion_reading": criterion,
        "verdict_basis": {
            "frozen_gate": actual,
            "boundary_probe_applied": bool(boundary.get("ran") and boundary.get("derived")),
            # BESIDE `frozen_gate`, never folded into it: the gate keeps meaning exactly
            # "the repo's own tests passed", and this says what an independent caller saw.
            "external_oracle": external.get("green"),
            "external_oracle_decided": bool(external.get("ran")
                                            and external.get("green") is False),
            "default_oracle": neutral.get("status"),
            "default_oracle_decided": neutral.get("status") == "red",
            "corpus_grade": corpus.get("status"),
            "corpus_grade_decided": corpus.get("status") == "red",
            "corpus_grade_identity": (corpus.get("bytes_identity") or {}).get(
                "identical_to_delivered"),
            "parent_reading": parent.get("status"),
            "parent_reading_decided": parent.get("status") == "red",
            # #1452: the request's backward-compatibility sentence, read from the two trees'
            # source text. `not-applicable` when the request never wrote such a sentence.
            "call_compat": compat.get("status"),
            "call_compat_decided": compat.get("status") == "red",
            "scenario": scenario.get("status"),
            "scenario_decided": scenario.get("status") == "red",
        },
        "boundary": boundary,
        "external": external,
        # #1279: the product's OWN reading (no --external-check needed). `external` stays
        # exactly what it was so every #1209/#1220 reading keeps its meaning.
        "default_oracle": neutral,
        # #1300: the caller-held reading. Additive; `default_oracle` keeps #1279's meaning.
        "parent_reading": parent,
        # #1452: the request's backward-compatibility clause as a static signature reading.
        # Additive; every reader above keeps its meaning.
        "call_compat": compat,
        # #1545: the task's own scenario, read by an ordinary caller on the delivered tree.
        # Additive; every reader above keeps its meaning.
        "scenario": scenario,
        # #1341: the corpus task's OWN grader, run outside this process. Additive: `external`
        # keeps #1209/#1220's meaning, `default_oracle` keeps #1279's, and this is the one
        # reading whose verdict is not produced by a program the delivery can write into.
        "corpus_grade": corpus,
        "writeback": writeback,
        "calls": outcome.calls,
        "wall_s": wall,
        "changed": applied,
        "applied": applied,
        "skipped": skipped,
        "restores": list(restores),
        # Leaf-side selection diagnostic, not proof of writeback to --repo.
        # `writeback` above remains authoritative for what actually landed.
        **({"delivered_revision": outcome.delivered_revision}
           if selection["chosen"] == "terminal" else {}),
        **({"retention_experiment": selection,
            "terminal_leaf": {**leaf_history, "claimed": bool(outcome.claimed),
                              "verified": bool(outcome.verified),
                              "delivered_revision": outcome.delivered_revision}}
           if retention else {}),
        # #1706: a file whose bytes this chain cannot carry as text - from the pristine
        # snapshot or from the delivery. Named so an empty `changed` list can be told apart
        # from "the candidate wrote nothing".
        "undecodable": list(undecodable),
        "gate": {
            "green": gate.green,
            "anomaly": gate.anomaly,
            "n_tests": gate.n_tests,
            "n_failed": gate.n_failed,
            "n_errors": gate.n_errors,
            "failed_ids": list(gate.failed_ids),
            "missing": list(gate.missing),
            "expected_files": list(gate.expected_files),
            "process_exit": gate.process_exit,
            # #1810: the gate's own "a genuine report produced this" flag. Without it
            # `gate_reading` cannot be recomputed from the receipt at all (#1787 measured
            # 0 `failed` from receipt bytes vs 48 with the flag). Additive: nothing above
            # or below changes value or meaning.
            "observed": bool(gate.observed),
            "detail": gate.detail,
            # #873: BESIDE the verdict, never inside it. `green` above still means exactly
            # "the repository's own frozen tests passed"; these say under which boundary.
            "provenance": gate.provenance,
            "sandbox": gate.sandbox,
            "isolation_verified": gate.isolation_verified,
            "isolation_disclosure": gate.isolation_disclosure,
        },
        # #1787: a three-word reading of the gate ALONE, so `verdict`'s prose (which is
        # about the whole run, every reader folded in) is not the only place "the tests
        # failed" and "no reading was taken" are told apart. Additive: every existing key
        # below and above keeps its exact value and meaning.
        "gate_reading": gate_reading(gate),
        "withheld": list(withheld),
        "gated_tree": gated_tree,
        "gated_tree_paths_source": gated_tree_paths_source,
        "gated_tree_worktree": str(copy),
        **({"judged_candidate": {"kind": selection["chosen"], "tree": str(copy),
                                 "patch": str(out_dir / "diff.patch"),
                                 "verdict": verdict, "changed_paths": sorted(applied),
                                 "sha256_by_path": judged_state},
            "landed_changes": {"paths": [], "writeback_requested": False,
                               "repo_unchanged": tree_digest(repo) == initial_repo_digest}}
           if retention else {}),
        "tree_identity": tree_identity,
        "judged_tree_integrity": integrity,
        "repo_untouched": {
            "git": is_git and is_git_after,
            "status_before": status_before,
            "status_after": status_after,
            # #1211: byte digest, not git porcelain. #1210's arms used non-git copies, where
            # `status_before == status_after == ""` made the old reading True no matter what
            # happened; it was vacuous exactly in the case it was supposed to cover.
            "unchanged": tree_identity["repo_bytes_unchanged_by_this_run"],
            "unchanged_basis": "sha256 of every deliverable file in --repo, before vs after",
            "git_status_unchanged": status_before == status_after,
            # #1210: when this is False the ONLY sanctioned cause is an applied writeback.
            # `writeback.applied` says whether that happened, and `writeback.files` carries
            # the per-file hashes that prove what landed is what was judged.
            "changed_by_writeback": bool(writeback.get("applied")),
        },
    }
    if review_candidate is not None:
        # Render after all terminal readers have finished. Never compare the staged work
        # copy, a cached observation, or the patch (which has a different base).
        try:
            comparison, evidence = render_review_comparison(out_dir)
            if evidence["review_tree_sha256"] != review_candidate["online"]["candidate_tree_sha256"]:
                raise ValueError("review tree no longer matches the captured candidate")
            if evidence["terminal_tree_sha256"] != manifest_sha256(tree_digest_of(copy)):
                raise ValueError("terminal tree changed during comparison")
            with tempfile.TemporaryDirectory(prefix="comparison-", dir=out_dir) as scratch:
                path = Path(scratch) / COMPARISON_NAME
                path.write_bytes(comparison)
                path.replace(out_dir / COMPARISON_NAME)
            review_candidate["comparison"] = evidence
        except (OSError, ValueError, RuntimeError) as exc:
            review_candidate["comparison_problem"] = str(exc)
        record["review_candidate"] = review_candidate
    (out_dir / "run.json").write_text(json.dumps(record, indent=2) + "\n")

    # Read-only audit of the ordinary output artifact, made after selection. A judge
    # receipt is captured at invocation time, not reconstructed from CLI flags here.
    delivered_tree = copy.relative_to(out_dir).as_posix()
    rejected = None
    if selection["chosen"] == "retained":
        terminal_tree = "grade/repo"
        rejected = {
            "candidate": "terminal", "tree": terminal_tree,
            "revision": terminal_revision,
            "tree_sha256_by_path": tree_digest_of(out_dir / terminal_tree),
            "reading": terminal_reading,
            "judge": external_evidence(selection["terminal"]["external"], terminal_tree),
        }
    write_delivery_record(
        out_dir,
        delivered={"candidate": selection["chosen"], "tree": delivered_tree,
                   "revision": ({"attempt": selection["attempt"]}
                                if rejected is not None else outcome.delivered_revision),
                   "tree_sha256_by_path": tree_digest_of(copy),
                   "reading": {"verdict": verdict, "frozen_gate_green": bool(gate.green),
                               "tree_intact": integrity.get("intact"), "eligible": eligible},
                   "judge": external_evidence(external, delivered_tree)},
        rejected=rejected,
        # #3223: the same closed-vocabulary reading as run.json, so an audit of delivery.json
        # alone can see a contradicted request and tell it apart from a red gate.
        criterion_reading=criterion,
        **({"review_candidate": review_candidate} if review_candidate is not None else {}),
        selection={"enabled": bool(retention), "chosen": selection["chosen"],
                   "basis": ONLINE_RETENTION_BASIS if rejected is not None else None,
                   **({"online": retained[3]} if rejected is not None else {})},
        writeback={"requested": bool(writeback.get("requested")),
                   "applied": bool(writeback.get("applied")),
                   "repo_unchanged": writeback.get("repo_unchanged")},
    )

    print(f"[repo]     {repo}")
    print(f"[out]      {out_dir}")
    if selection["chosen"] == "retained":
        print("[claim]    retained candidate has no leaf claim; see terminal_leaf for history")
    else:
        print(f"[claim]    claimed={claimed} basis={outcome.claimed_basis} "
              f"signal={outcome.signal} stop={outcome.stop_reason or 'n/a'} "
              f"exhausted={outcome.exhausted}")
    print(f"[actual]   gate_green={gate.green} anomaly={gate.anomaly or 'none'} "
          f"tests={gate.n_tests} failed={gate.n_failed} errors={gate.n_errors}")
    print(f"[isolation] {gate.isolation_disclosure or 'bwrap boundary applied to this gate run'}")
    print(f"[quadrant] {quad}  (verified: {vquad})")
    print(f"[changed]  {len(record['changed'])} file(s): "
          f"{', '.join(record['changed']) or 'none'}")
    print(f"[skipped]  {len(skipped)} file(s) not applied")
    if undecodable:
        named = "; ".join(f"{item['path']} ({item['why']})" for item in undecodable)
        print(f"[undecodable] {len(undecodable)} file(s) could not be carried as text: "
              f"{named}")
    print(f"[repo-untouched] git={record['repo_untouched']['git']} "
          f"unchanged={record['repo_untouched']['unchanged']} (basis: bytes; "
          f"git_status_unchanged={record['repo_untouched']['git_status_unchanged']})")
    print(f"[tree]     repo==judged: {tree_identity['all_identical']} "
          f"missing={tree_identity['missing_in_repo']} extra={tree_identity['extra_in_repo']} "
          f"differing={tree_identity['differing']}")
    print(f"[judged]   {_tamper_line(integrity)}")
    print(f"[boundary] {_boundary_line(boundary)}")
    print(f"[neutral]  {_default_line(neutral)}")
    print(f"[parent]   {_parent_line(parent)}")
    print(f"[compat]   {_call_compat_line(compat)}")
    print(f"[corpus]   {_corpus_line(corpus)}")
    print(f"[scenario] {_scenario_line(scenario)}")
    print(f"[external] {_external_line(external)}")
    print(f"[verdict]  {verdict}")
    # #3223: printed ONLY when a criterion is contradicted, and it names the separate gate
    # reading in the same line so the two books are never mistaken for one. A satisfied or
    # unverifiable run prints nothing here; delivery.json still carries `criterion_reading`.
    notice = criterion_notice(criterion, gate)
    if notice is not None:
        print(notice)
    if "judged_candidate" in record:
        print(f"[candidate] {selection['chosen']}; reviewed tree: {copy}")
        print("[landed]   0 files; writeback not requested")
        print("[writeback] not requested (retention is read-only)")
    elif review_requested:
        print("[writeback] not requested (--retain-candidate is read-only)")
    else:
        print(f"[writeback] {_writeback_line(writeback)}")
    if review_candidate is not None:
        print(f"[review]   {out_dir / REVIEW_TREE} (review only; not certified, selected or applied)")
        if "comparison" in review_candidate:
            print(f"[review]   earlier vs terminal: {out_dir / COMPARISON_NAME} (report, not a patch)")
        else:
            print(f"[review]   comparison not available: {review_candidate['comparison_problem']}")
        print("[review]   diff.patch still describes the terminal candidate against the original snapshot")
    elif review_requested:
        print(f"[review]   not exported: {review_problem or 'no distinct earlier candidate with an on-run own-test pass'}")

    # #1824: FOUR exit states, because a shell or CI caller sees only this number and
    # before this it could not separate the two cases a user most needs apart.
    #
    #   0  the delivery was accepted under a range of evidence
    #   3  NOT-ESTABLISHED: the frozen gate never produced a reading, so nothing here says
    #      the repository's own tests pass or fail. Exit 1 used to cover this and a
    #      genuine test failure alike. Measured on the 289 receipts recorded before #1810:
    #      57 said a reading had failed and 31 said no reading was taken, all on exit 1.
    #      A reader who sees 3 must not be told his code failed.
    #   2  the acceptance is INVALID because an attempted reading could not run (neither a
    #      pass nor a verdict against the delivery). Left exactly as #1695 defined it: the
    #      gate itself was green here, a LATER reader was unavailable.
    #   1  NOT SUCCESS, i.e. a reading disagreed
    #
    # 3 rather than reusing 2: on the same population 2 already meant "gate green, another
    # reader unavailable", and folding the gate-never-ran case into it would have made one
    # number mean two opposite things. Nothing that exited 1, 2 or 3 before changes value.
    #
    # #4479: a FIFTH value, 4, for "the gate passed AND the request's own ledger contradicted
    # a criterion". It replaces 0 only, so it cannot mask any of the three above; the
    # criterion reading is passed in rather than recomputed here, so what the receipt says
    # and what the exit code says come from one object.
    return exit_status(verdict, gate, criterion)


def exit_status(verdict: str, gate=None, criterion: dict | None = None) -> int:
    """The process exit code: what a shell or CI caller can see when nothing else is read.

    #1824: four values, because before this the two cases a user most needs apart shared
    one number. Measured on the 289 receipts recorded before #1810 (all on exit 1):
    57 whose frozen gate said a reading had FAILED, 31 whose gate took NO reading.
    A caller doing `run_task.py ... || alert` could not tell his code from my tooling.

      0  accepted under a range of evidence, with no contradicted criterion
      4  #4479: the frozen gate PASSED, and the request's own ledger says an observed
         check contradicted a criterion. This is the fifth value, not a reuse of 1:
         1 means a READER disagreed, and folding "the request was not met while the
         repository's tests passed" into it would hide which book spoke.
      3  the frozen gate took NO reading - nothing here says the tests pass or fail
      2  #1695's ACCEPTANCE INVALID: the gate was green, a LATER reader was unavailable
      1  a reading disagreed (including a genuine test failure)

    3, not 2: on that population 2 already meant "gate green, another reader
    unavailable", the opposite situation. Reusing it would have made one number mean
    two opposite things. `gate=None` (no gate available) keeps 1 rather than claiming
    "no reading" about a gate that was never consulted.

    #4479: `criterion` is the OPTIONAL reading from :func:`criterion_reading`. Only the
    word `violated` changes anything, and only on the branch that returned 0 before, so
    1, 2 and 3 cannot be masked by it. `not-established` and `no-criteria` change NOTHING:
    a reading that could not discriminate must never be reported as a contradicted
    request. A caller that omits `criterion` keeps the old four values exactly, which is
    what makes this change reversible without touching the receipt.
    """
    if verdict.startswith("SUCCESS"):
        if isinstance(criterion, dict) and criterion.get("reading") == "violated":
            return EXIT_CODE_REQUEST_CONTRADICTED
        return 0
    if verdict.startswith("ACCEPTANCE INVALID"):
        return 2
    if gate is not None and gate_reading(gate) == "not-established":
        return 3
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="the local repository to fix")
    parser.add_argument("--request-file", help="file holding the task request")
    parser.add_argument("--request", help="the task request text")
    parser.add_argument("--criterion", action="append", default=[], metavar="BEHAVIOR",
                        help="explicit behavior to verify, repeat for multiple criteria")
    parser.add_argument("--provider", default="fake", choices=["fake", "deepseek", "llama"])
    parser.add_argument("--fake-script", help="JSON script for the fake provider")
    parser.add_argument("--server", help="model server URL for --provider llama")
    parser.add_argument("--calls", type=int, default=8, help="model-call budget")
    parser.add_argument("--mode", default="test", choices=list(VERIFICATION_MODES))
    parser.add_argument("--hours", type=float, default=1.0, help="wall-clock budget")
    parser.add_argument("--timeout", type=int, default=300, help="gate pytest timeout (s)")
    parser.add_argument("--out", required=True,
                        help="new output directory outside the input repository")
    parser.add_argument("--boundary", default="report", choices=["report", "on", "off"],
                        help="how much weight the probe's reading carries: report (default) "
                             "prints assertions derived from the request's words but never "
                             "changes the verdict; on lets a stated-but-violated behavior take "
                             "the verdict down; off skips the probe and reports the frozen "
                             "gate alone")
    parser.add_argument("--corpus-task", metavar="DIR",
                        help="the bench/corpus task directory (request.md + repo/ + checks.py) "
                             "this repository came from; when given, the task's OWN grader "
                             "(bench/external_score.py) reads the delivered files in its own "
                             "process on its own copy, and a disagreement with the frozen gate "
                             "decides (#1341). It is only a reading of this delivery when "
                             "--repo is that task's pristine tree, which is checked")
    parser.add_argument("--external-check", metavar="SCRIPT",
                        help="an absolute path OUTSIDE --repo and outside the delivered tree "
                             "to a caller-shaped script; it runs against the delivered bytes and "
                             "its exit status decides when it disagrees with the frozen gate "
                             "(see #1209 CRITERIA.md criterion 5)")
    parser.add_argument("--retain-candidate", action="store_true",
                        help="experimental, test mode: with no external check, save one earlier "
                             "candidate with on-run own-test evidence for review only; with an external "
                             "check, consider it after terminal rejection; incompatible with --writeback")
    parser.add_argument("--writeback", action="store_true",
                        help="deliver the judged bytes onto --repo, but only when the verdict is "
                             "SUCCESS and an --external-check actually passed the same tree "
                             "(#1210); a refusal leaves --repo byte-identical")
    parser.add_argument("--keep", action="store_true",
                        help="keep the isolated work copy (it is kept by default)")
    args = parser.parse_args(argv)
    if args.retain_candidate and args.writeback:
        parser.error("--retain-candidate is read-only and cannot be combined with --writeback")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
