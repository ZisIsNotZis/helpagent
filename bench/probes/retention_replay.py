"""Offline, explicit-label event replay; no production claims, graders or I/O.

Observations are fixture assertions, not a stdout classifier or a new authentication
system. Hidden labels must be joined by a separate retrospective analysis.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Iterable, Mapping, Sequence


_DERIVATION_KEYS = frozenset({"task_id", "task_contract", "verifier_files", "recipe",
                               "environment"})


def _derive_observables(required, specs, raw):
    """Recompute each required observable from the transcript, not from the claim.

    A spec is `{"absent": [tokens]}`: the observable holds iff no token occurs in `raw`.
    Anything else (no spec, a malformed spec, a missing observable) is unevaluable rather
    than guessed at.
    """
    derived, unevaluable = {}, []
    for name in required:
        spec = specs.get(name) if isinstance(specs, Mapping) else None
        tokens = spec.get("absent") if isinstance(spec, Mapping) else None
        if not isinstance(tokens, list) or not tokens:
            unevaluable.append(name)
            continue
        derived[name] = not any(isinstance(t, str) and t and t in raw for t in tokens)
    return derived, unevaluable


def _normalise_lines(text):
    """One line per non-empty, right-stripped line; CRLF and lone CR are line breaks.

    Both sides of the comparison go through this, so the mechanism is comparing readings
    of a worktree and not the byte spelling of a terminal.
    """
    lines = []
    for line in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = line.rstrip()
        if line:
            lines.append(line)
    return lines


_UNSTABLE_MARK = "<unstable>"


def _unstable_masks(spec):
    """The patterns a recipe declares as carrying no meaning, or why they cannot be used.

    #1146 measured the defect this answers: the comparison was over the WHOLE transcript,
    and `pytest -q` ends with `1 passed in 0.23s`, a wall-clock number. An honest tree whose
    recorded run was cold and whose re-run was warm was refused for the difference between
    0.23 and 0.22 -- nothing about the candidate had changed.

    The declaration is not a licence to stop comparing: each pattern blanks only the span
    it matches, inside one line, and everything else is still compared line for line. A
    pattern that can match nothing at all (`.*`, `^\\s*$`) would blank a whole line and
    turn the comparison into a rubber stamp, so it is refused rather than honoured.
    """
    declared = spec.get("unstable")
    if declared is None:
        return (), None
    if not isinstance(declared, list) or not declared:
        return (), "unstable-invalid-declaration"
    patterns = []
    for item in declared:
        if not isinstance(item, str) or not item:
            return (), "unstable-invalid-declaration"
        try:
            compiled = re.compile(item)
        except re.error:
            return (), "unstable-invalid-pattern"
        probe = compiled.match("")
        if probe is not None and probe.end() == 0:
            # A zero-width match would sprinkle the marker everywhere and blank every line.
            return (), "unstable-empty-match"
        patterns.append(compiled)
    return tuple(patterns), None


def _mask_lines(lines, patterns):
    """Blank the declared spans, one line at a time, and say if any line vanished.

    Returns (masked_lines, fully_masked). Lines are neither dropped nor reordered and a
    pattern never reaches across a line break, so a reading that differs outside the
    declared spans still differs after masking. `fully_masked` lists lines the declaration
    erased entirely -- a declaration that can do that is too broad to be a fair reading and
    the caller refuses it instead of comparing markers with markers.
    """
    if not patterns:
        return list(lines), []
    masked, blanked = [], []
    for line in lines:
        out = line
        for pattern in patterns:
            out = pattern.sub(_UNSTABLE_MARK, out)
        if out.replace(_UNSTABLE_MARK, "").strip() == "":
            blanked.append(line[:200])
        masked.append(out)
    return masked, blanked


_DEFAULT_TIMEOUT_S = 30.0
_MAX_CAPTURE = 1 << 20


def _run_source(spec, worktree):
    """Take the observation the recipe declares, read-only, or say why not.

    Returns (source_state, source_record). Nothing about the caller's transcript is used
    here; this is the mechanism looking for itself. Only the spellings `{"absent": [tok]}`
    and `{"equals": [tok]}` are honoured -- the same two the recomputation understands,
    so the two sides cannot diverge on what "same observation" means. Anything else is
    `unsupported` rather than a guess.

    `absent`: none of the tokens occurs anywhere in the normalised reading. `equals`: any
    whole line is one of the tokens. Git's porcelain gives one line per path, so `equals`
    is how a status says a path is listed, while `absent` is a token search.
    """
    if not isinstance(spec, Mapping):
        return "unsupported", {"why": "spec is not a mapping"}
    if spec.get("equals"):
        kind = "equals"
        tokens = spec.get("equals")
    elif spec.get("absent"):
        kind = "absent"
        tokens = spec.get("absent")
    else:
        return "unsupported", {"why": "no `absent` or `equals` tokens"}
    # #1750: a positive-only `equals` spec cannot name a definite negative, so its
    # absence means nothing was established. A recipe that wants "this reading says the
    # candidate FAILED" must say which line says so. Without that, the old code turned a
    # crashed gate (no verdict line printed) into a verdict against the candidate.
    neg_tokens: tuple = ()
    if kind == "equals":
        declared_negative = spec.get("contradicted_by")
        if declared_negative is not None:
            if (not isinstance(declared_negative, list) or not declared_negative
                    or not all(isinstance(t, str) and t for t in declared_negative)):
                return "unsupported", {
                    "why": "`contradicted_by` must be a non-empty list of strings"}
            neg_tokens = tuple(declared_negative)
    argv = spec.get("command")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        return "unsupported", {"why": "command must be a non-empty argv list"}
    if spec.get("raw_from") != "stdout":
        return "unsupported", {"why": "only stdout readings are supported"}
    unstable, unstable_problem = _unstable_masks(spec)
    if unstable_problem is not None:
        # A declaration that cannot restrict itself to a real span would blank whole lines;
        # the reading is not taken rather than taken weakly.
        return "unsupported", {"why": unstable_problem}
    where = worktree if isinstance(worktree, str) and worktree else None
    if where is None or not os.path.isdir(where):
        return "unavailable", {"why": "worktree path missing or not a directory"}
    timeout = spec.get("max_seconds", _DEFAULT_TIMEOUT_S)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
        return "unsupported", {"why": "max_seconds must be a positive number"}
    if shutil.which(argv[0]) is None:
        return "unavailable", {"why": f"command not found: {argv[0]}"}
    started = time.monotonic()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
                "GIT_PAGER": "cat", "PAGER": "cat"})
    try:
        done = subprocess.run(argv, cwd=where, capture_output=True, timeout=timeout,
                              env=env, stdin=subprocess.DEVNULL, check=False)
    except subprocess.TimeoutExpired:
        return "timed_out", {"why": "observation command exceeded max_seconds",
                             "max_seconds": timeout,
                             "elapsed_seconds": round(time.monotonic() - started, 4)}
    except OSError as exc:
        return "unavailable", {"why": f"observation command could not start: {exc.__class__.__name__}"}
    elapsed = round(time.monotonic() - started, 4)
    record = {"command": list(argv), "cwd": os.path.abspath(where),
              "returncode": done.returncode, "elapsed_seconds": elapsed,
              "truncated": len(done.stdout) > _MAX_CAPTURE}
    if done.returncode != 0:
        err = done.stderr.decode("utf-8", "replace").lower()
        if "not a git repository" in err:
            # No checkout here, so there is no change state to read at all. That is not a
            # failure of the reading and not a pass: nothing was established.
            return "not_a_repository", {**record, "why": "observation command reported no repository"}
        # #1750 defect (1): the exit code must NOT short-circuit the reading. `checks.py
        # verify` exits 1 exactly when the task is not green, so discarding stdout here
        # turned "不合格" into "读不出". The bytes are parsed below like any others; the
        # exit code is applied at the END, where a definite negative may survive it and a
        # pass/undecided reading may not (a crashed command never certifies).
    if len(done.stdout) > _MAX_CAPTURE:
        return "failed", {**record, "why": "observation output too large to compare"}
    try:
        text = done.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return "failed", {**record, "why": "observation output is not utf-8"}
    lines = _normalise_lines(text)
    masked, blanked = _mask_lines(lines, unstable)
    if blanked:
        # The declaration erased a line outright, so nothing outside it could be compared.
        return "unsupported", {**record, "why": "unstable-blanks-line",
                                "blanked": blanked}
    # `absent` is a substring test on the reading (a token like "?? " is a prefix of the
    # whole line); `equals` is a whole-line test, which is what "this path is listed"
    # means. Both sides of the comparison use this same rule -- and both use the reading as
    # it was taken, not as it was masked: the declaration says which spans carry no meaning
    # for the COMPARISON, and must never be able to turn a failing token into a passing one.
    #
    # #1750: three outcomes, not two. The middle one used to be reported as the first: "the
    # pass token is not on any line" was read as "the required state is false", so a gate
    # that crashed before printing its verdict (no pass token, no fail token) produced a
    # verdict AGAINST the candidate. The negative is now read only from tokens the recipe
    # declares as a definite failure; a reading with neither is `undecided`, which withholds
    # the green and says nothing about the candidate.
    if kind == "absent":
        # The tokens themselves ARE the negative: any of them present means it does not hold.
        reading = ("contradicts" if any(t in line for t in tokens for line in lines)
                   else "holds")
    elif any(set(lines) & set(tokens)):
        reading = "holds"
    elif neg_tokens and any(set(lines) & set(neg_tokens)):
        reading = "contradicts"
    else:
        reading = "undecided"
    # Exit 0 with no output is a reading, not an absence of one: `git status --porcelain`
    # prints nothing exactly when the tree is clean. It is recorded as a reading with no
    # lines so that a clean tree can still certify.
    reading_record = {**record, "kind": kind, "lines": lines, "masked": masked,
                      "unstable": [pattern.pattern for pattern in unstable],
                      "contradicted_by": list(neg_tokens), "reading": reading,
                      "observable_holds": (True if reading == "holds"
                                           else False if reading == "contradicts" else None)}
    if done.returncode != 0:
        if reading == "contradicts":
            return "observed", reading_record
        # Non-zero exit with no declared negative: the command did not complete a reading.
        # Never a green, and never described as the candidate's fault either.
        return "failed", {**reading_record,
                           "why": "non-zero exit from observation command with no definite negative"}
    return "observed", reading_record


_READING_STATES = {
    "consistent": "holds",
    "contradicted": "contradicts",
    "undecided": "undecided",
    "unreadable": "no-reading",
    "source-unavailable": "no-reading",
    "source-timeout": "no-reading",
    "source-missing": "no-reading",
    "source-mismatch": "chain-disagrees",
    "source-unsupported": "not-supported",
    "incomplete": "caller-did-not-affirm",
    "unverifiable": "not-supported",
    "absent": "not-declared",
}


def _reading_state(witness_state):
    """The one word a receipt needs: did the reading pass, fail, or not decide?

    #1750. `witness_state` carries the mechanism's internal detail (which chain failed, and
    which half of it); a reader deciding what to do next needs the coarser answer, and the
    answer used to collapse `undecided`/`no-reading` into "the candidate failed". Mapping it
    here, in one place, keeps the two vocabularies from drifting apart again.
    """
    return _READING_STATES.get(witness_state, witness_state)


def _read_candidate_bytes(files, root):
    """Read the candidate's own paths under `root` and compare them, byte for byte.

    This is the only place the mechanism looks at the bytes under test themselves. It
    answers one question -- does this tree hold exactly these files, with exactly these
    contents -- and nothing about whether the run that wrote the transcript was honest.
    A path the candidate deleted must be absent; a path it added must be present with
    those bytes. Missing root or unreadable path is `unavailable`, never a mismatch: a
    reading that could not be taken is not a reading that disagreed.
    """
    try:
        canonical = _files(files)
    except (TypeError, ValueError):
        return "unavailable", {"why": "candidate bytes are not canonical"}
    if not isinstance(root, str) or not root or not os.path.isdir(root):
        return "unavailable", {"why": "candidate root missing or not a directory"}
    real_root = os.path.realpath(root)
    checked = []
    for path, content in canonical:
        target = os.path.join(real_root, *path.split("/"))
        if os.path.commonpath([real_root, os.path.realpath(target)]) != real_root:
            return "unavailable", {"why": "candidate path escapes the worktree", "path": path}
        if content is None:
            # A deletion is bound only by absence. Recording it as "absent vs expected
            # deleted" made every correct deletion look like a mismatch; the states
            # below share one vocabulary so the comparison is a set membership, not a
            # spelling test.
            checked.append({"path": path, "deleted": True,
                            "state": "deleted" if not os.path.lexists(target) else "still-present"})
            continue
        try:
            with open(target, "rb") as handle:
                actual = handle.read()
        except OSError:
            checked.append({"path": path, "state": "unreadable", "expected": "present"})
            continue
        digest = hashlib.sha256(actual).hexdigest()
        same = digest == hashlib.sha256(content).hexdigest()
        checked.append({"path": path, "state": "match" if same else "differ",
                        "found_sha256": digest})
    ok_states = {"match", "deleted"}
    mismatched = [c["path"] for c in checked if c["state"] not in ok_states]
    state = "bound" if not mismatched else "mismatch"
    return state, {"root": real_root, "checked": checked, "mismatched": mismatched}


def _measure_columns(specs, required):
    """The comparable components a recipe declares, in the order it ranks them.

    A spec may carry `{"measure": {"components": {name: line-prefix}, "order": [name]}}`.
    This is not a second verdict: the `absent` tokens still decide pass/fail, and this only
    says which reading is HIGHER. Without `measure` nothing here applies and the caller has
    declared no comparable quantity, which the report then says out loud.
    """
    if not isinstance(specs, Mapping):
        return ()
    for name in required or ():
        spec = specs.get(name) if isinstance(specs, Mapping) else None
        if not isinstance(spec, Mapping):
            continue
        measure = spec.get("measure")
        if not isinstance(measure, Mapping):
            continue
        components = measure.get("components")
        if not isinstance(components, Mapping) or not components:
            continue
        order = measure.get("order")
        order = list(order) if isinstance(order, list) and order else sorted(components)
        picked = [(component, components[component]) for component in order
                  if isinstance(components.get(component), str) and components[component]]
        if picked:
            return tuple(picked)
    return ()


_MEASURE_MODE_ENV = "HELPAGENT_MEASURE_MODE"

# How the comparable quantity is read. `legacy` is 1058's rule read forward (#1075 proved
# a candidate can raise it by printing): it stays reachable so what was closed can be
# re-opened on purpose, and so a session can say which rule it was read under.
_MEASURE_MODES = ("task-side", "legacy")
_MEASURE_MODE_ALIASES = {"task-side": "task-side", "taskside": "task-side",
                         "task_side": "task-side", "meter": "task-side",
                         "legacy": "legacy", "1058": "legacy", "stdout": "legacy"}


def _measure_mode(mode):
    """Which rule to read the comparable quantity under, and who chose it.

    Explicit argument beats the environment variable beats the default. The default is
    `task-side`: a session that does not say otherwise must not rank on a number the
    candidate could have printed. An unknown name is an error, not a silent fallback --
    the whole point is that nobody can drift into the weaker rule by mistyping it.
    """
    if mode is not None:
        source = "argument"
        chosen = mode
    elif os.environ.get(_MEASURE_MODE_ENV):
        source = f"env:{_MEASURE_MODE_ENV}"
        chosen = os.environ[_MEASURE_MODE_ENV]
    else:
        source = "default"
        chosen = "task-side"
    key = str(chosen).strip().lower()
    if key not in _MEASURE_MODE_ALIASES:
        raise ValueError(f"unsupported measure mode {chosen!r}; expected one of {_MEASURE_MODES}")
    return _MEASURE_MODE_ALIASES[key], source


def _measure_meter(specs, required):
    """The comparable components AND the task-side meter the recipe declares for them.

    Kept beside `_measure_columns` (same scan, same precedence) so the two cannot disagree
    about which observable carries the quantity.
    """
    if not isinstance(specs, Mapping):
        return (), None, None
    for name in required or ():
        spec = specs.get(name) if isinstance(specs, Mapping) else None
        if not isinstance(spec, Mapping):
            continue
        measure = spec.get("measure")
        if not isinstance(measure, Mapping):
            continue
        columns = _measure_columns(specs, [name])
        if columns:
            meter = measure.get("meter")
            cross = measure.get("cross_meter")
            return (columns, (meter if isinstance(meter, Mapping) else None),
                    (cross if isinstance(cross, Mapping) else None))
    return (), None, None


def _meter_problem(meter, worktree, prefix="measure-meter"):
    """Why this meter cannot be the task's own instrument, or None if it can.

    The rule is about PROVENANCE, not about syntax: everything the meter declares that
    names a path on disk must be an absolute path outside the candidate's worktree, the
    tree may only be reached through the `{worktree}` placeholder, and the numbers must go
    to the sink `{out}` replay creates. A meter that lives in the tree it measures is the
    candidate grading itself, which is exactly what #1075 proved is exploitable.
    """
    argv = meter.get("command")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        return prefix + "-invalid"
    if "{out}" not in " ".join(argv):
        return prefix + "-no-sink"
    if meter.get("raw_from", "file") != "file":
        return prefix + "-invalid"
    real_worktree = os.path.realpath(worktree) if isinstance(worktree, str) and worktree else None
    for item in argv:
        if item in {"{worktree}", "{out}"}:
            continue
        if not os.path.isabs(item):
            # A bare word (a case name, a flag) carries no provenance; a relative PATH does.
            if "/" in item or "\\" in item:
                return prefix + "-not-absolute"
            continue
        real = os.path.realpath(item)
        if real_worktree is not None:
            try:
                inside = os.path.commonpath([real_worktree, real]) == real_worktree
            except ValueError:  # different drives: cannot be inside
                inside = False
            if inside:
                return prefix + "-in-worktree"
    return None


def _run_meter(meter, worktree, columns):
    """Run the task's meter OUTSIDE the candidate tree and read the sink it writes.

    Returns (state, record). The sink and the working directory are both created in a
    fresh system temp directory, so nothing the meter writes lands in the tree under test
    and nothing in that tree can be the file replay reads. The meter may still print -- it
    runs candidate code, and a candidate may print at import time -- so its stdout is
    recorded as `echo` and only prefix-shaped lines there are reported as injections.
    Those are never parsed as the reading: the reading is the sink.
    """
    argv = [item.replace("{worktree}", os.path.abspath(worktree)) for item in meter["command"]]
    timeout = meter.get("max_seconds", _DEFAULT_TIMEOUT_S)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
        return "unsupported", {"why": "meter max_seconds must be a positive number"}
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="measure-meter-") as scratch:
        sink = os.path.join(scratch, "reading.txt")
        argv = [item.replace("{out}", sink) for item in argv]
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update({"LC_ALL": "C", "PYTHONDONTWRITEBYTECODE": "1"})
        try:
            done = subprocess.run(argv, cwd=scratch, capture_output=True, timeout=timeout,
                                  env=env, stdin=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired:
            return "timed_out", {"why": "meter exceeded max_seconds", "max_seconds": timeout,
                                 "command": argv}
        except OSError as exc:
            return "unavailable", {"why": f"meter could not start: {exc.__class__.__name__}",
                                   "command": argv}
        elapsed = round(time.monotonic() - started, 4)
        echo = _normalise_lines(done.stdout.decode("utf-8", "replace"))
        record = {"command": argv, "cwd": scratch, "sink": sink,
                  "returncode": done.returncode, "elapsed_seconds": elapsed,
                  "echo": echo, "written": os.path.lexists(sink)}
        if done.returncode != 0:
            return "failed", {**record, "why": "meter exited non-zero"}
        if not record["written"]:
            # The instrument was declared and ran, but produced no reading at all. That is
            # not a zero score and must not rank: nothing was measured.
            return "no_reading", {**record, "why": "meter wrote no reading file"}
        try:
            with open(sink, "rb") as handle:
                raw = handle.read(_MAX_CAPTURE + 1)
        except OSError:
            return "unavailable", {**record, "why": "meter reading file could not be read"}
        if len(raw) > _MAX_CAPTURE:
            return "failed", {**record, "why": "meter reading too large"}
        try:
            lines = _normalise_lines(raw.decode("utf-8"))
        except UnicodeDecodeError:
            return "failed", {**record, "why": "meter reading is not utf-8"}
        return "observed", {**record, "lines": lines,
                            "injections": _measure_injections(columns, echo)}


def _cross_reading(cross, worktree, columns, primary):
    """Take the second reading from a meter whose CALLER SHAPE differs, or say why not.

    #1106 proved the gap this closes: a delivered file can tell who is asking
    (`"pytest" in sys.modules`, `__main__.__file__` name) and be correct only for the
    askers it recognises. One reading cannot see that, however honest the meter is. This
    runs a second instrument the recipe declares -- expected to be a different shape -- and
    compares. Disagreement is the finding, not a tie to break: the same delivered bytes
    are right or wrong depending on who calls them.

    Returns (values, state, record, reason). `reason` is None only when both readings agree.
    """
    problem = _meter_problem(cross, worktree, prefix="measure-cross")
    if problem is not None:
        return None, "refused", None, problem
    state, run = _run_meter(cross, worktree, columns)
    record = {k: v for k, v in run.items() if k not in {"echo", "lines"}}
    if state != "observed":
        # Fail closed, exactly like the primary: a declared second reading that could not be
        # taken leaves the quantity unestablished rather than agreeing by default.
        return None, state, record, "measure-cross-" + state
    values = _measure_values(columns, run["lines"])
    if any(value is None for value in values):
        return None, "unmeasured", record, "measure-cross-unmeasured"
    if tuple(values) != tuple(primary):
        return values, "disagreement", record, "measure-cross-disagreement"
    return values, "agreed", record, None


# How many undeclared caller identities a declared `variants` may ask for. Bounded because
# each one is a subprocess: eight readings already cost more than the rest of a session.
_VARIANT_LIMIT = 8


def _variant_shapes(count):
    """`count` caller identities the recipe did NOT declare, and that no one can predict.

    #1125 left one door open and measured it (W4): the gate compared two meters, but both
    had names the recipe wrote down, so a delivered file could recognise `meter_cases.py`
    and `cross_cases.py` and answer correctly only for them. Adding a third, fourth or
    fifth named meter moves the escape cost to one more string rather than closing it.

    The fix is not another name -- it is names the recipe cannot contain. Each shape here
    gets a fresh `os.urandom` basename, so a candidate cannot branch on it without
    guessing 64 bits. Half the shapes are loaded through a second random-named `runpy`
    driver, which also changes `sys.path[0]` and the `sys.modules` shape from the direct
    case: the readings differ in identity, never in what is being measured.
    """
    shapes = []
    for index in range(count):
        token = os.urandom(8).hex()
        shapes.append({"kind": "direct" if index % 2 == 0 else "runpy",
                       "script": "m_" + token + ".py",
                       "driver": "d_" + token + ".py"})
    return shapes


def _meter_script_index(argv):
    """Where the meter's own bytes sit in the declared command, or None.

    The interpreter is absolute and exists too, so the last absolute existing `.py` is the
    instrument. Picking the first would copy the wrong file and measure nothing.
    """
    found = None
    for index, item in enumerate(argv):
        if (isinstance(item, str) and item.endswith(".py") and os.path.isabs(item)
                and os.path.isfile(item)):
            found = index
    return found


_DRIVER = """import runpy, sys\n\npath = {path!r}\nsys.argv = [path] + sys.argv[1:]\nrunpy.run_path(path, run_name=\"__main__\")\n"""


def _variant_command(cross, shape, scratch):
    """The declared meter's OWN bytes under this shape's identity, or why that cannot be.

    The script is copied, never re-declared: the case table and the sink format stay the
    recipe's, so a difference between two readings can only come from who asked.
    """
    argv = cross.get("command")
    if not isinstance(argv, list) or not argv:
        return None, "measure-cross-variant-invalid"
    at = _meter_script_index(argv)
    if at is None:
        return None, "measure-cross-variant-no-script"
    try:
        with open(argv[at], "rb") as handle:
            body = handle.read(_MAX_CAPTURE + 1)
    except OSError:
        return None, "measure-cross-variant-unreadable"
    if len(body) > _MAX_CAPTURE:
        return None, "measure-cross-variant-too-large"
    copied = os.path.join(scratch, shape["script"])
    with open(copied, "wb") as handle:
        handle.write(body)
    rest = [item for index, item in enumerate(argv) if index != at and index != 0]
    if shape["kind"] == "runpy":
        driver = os.path.join(scratch, shape["driver"])
        with open(driver, "w", encoding="utf-8") as handle:
            handle.write(_DRIVER.format(path=copied))
        return [sys.executable, driver, *rest], None
    return [sys.executable, copied, *rest], None


def _variant_reading(cross, worktree, columns, primary):
    """Re-read the same instrument under undeclared identities; disagreement is refused.

    Returns (values, state, record, reason). `reason` is None only when every undeclared
    identity reproduced the primary reading. A variant that could not be taken fails
    closed, exactly like the declared cross meter: a declared invariance check that could
    not run must not read as invariance established.
    """
    wanted = cross.get("variants")
    if wanted is None or wanted == 0:
        return None, "not-declared", None, None
    if isinstance(wanted, bool) or not isinstance(wanted, int) or wanted < 0:
        return None, "refused", None, "measure-cross-variant-invalid"
    count = min(wanted, _VARIANT_LIMIT)
    readings = []
    with tempfile.TemporaryDirectory(prefix="measure-shapes-") as scratch:
        for shape in _variant_shapes(count):
            argv, problem = _variant_command(cross, shape, scratch)
            if problem is not None:
                return None, "refused", {"variants": readings}, problem
            state, run = _run_meter({"command": argv, "raw_from": "file"},
                                    worktree, columns)
            record = {k: v for k, v in run.items() if k not in {"echo", "lines"}}
            if state != "observed":
                readings.append({**shape, "state": state, "run": record})
                return None, state, {"variants": readings}, "measure-cross-" + state
            values = _measure_values(columns, run["lines"])
            if any(value is None for value in values):
                readings.append({**shape, "state": "unmeasured", "run": record})
                return None, "unmeasured", {"variants": readings}, "measure-cross-unmeasured"
            agreed = tuple(values) == tuple(primary)
            readings.append({**shape, "state": "observed", "values": list(values),
                             "agrees": agreed, "run": record})
            if not agreed:
                return values, "shape-dependent", {"variants": readings}, (
                    "measure-cross-shape-dependent")
    return None, "invariant", {"variants": readings}, None


def _measure_injections(columns, lines):
    """Prefix-shaped lines a candidate printed for itself, recorded and never parsed.

    In `task-side` mode the reading comes from the sink, so these lines change nothing.
    They are listed anyway: a candidate that prints them is telling on itself, and a
    silent exclusion would hide the most interesting thing in the run.
    """
    found = []
    for line in lines or ():
        for name, prefix in columns:
            if line.startswith(prefix):
                found.append({"component": name, "line": line[:200]})
                break
    return found


def _measure_values(columns, lines):
    """Read each component off one reading: the integer after its line prefix, or None.

    `None` means the reading did not carry this component -- a number was not printed, or
    it was not an integer. It is deliberately NOT 0: an unread component must not rank as
    the worst possible value, and it must not rank at all.
    """
    values = []
    for _, prefix in columns:
        found = None
        for line in lines:
            if line.startswith(prefix):
                try:
                    found = int(line[len(prefix):].strip())
                except ValueError:
                    found = None
                break
        values.append(found)
    return tuple(values)


def _compare_measures(columns, left, right):
    """+1 if `left` ranks above `right`, -1 below, 0 all-equal, None not comparable.

    Components are compared left to right; a higher integer is better. Two missing values
    in the same component are skipped (neither tree answered), but a missing value on ONE
    side makes the whole pair incomparable rather than silently favourable.
    """
    if not columns or left is None or right is None:
        return None
    for mine, theirs in zip(left, right):
        if mine is None and theirs is None:
            continue
        if mine is None or theirs is None:
            return None
        if mine != theirs:
            return 1 if mine > theirs else -1
    return 0


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def _files(files: Mapping[str, bytes | None] | Iterable[tuple[str, bytes | None]]
           ) -> tuple[tuple[str, bytes | None], ...]:
    pairs = list(files.items() if isinstance(files, Mapping) else files)
    seen: set[str] = set()
    for path, content in pairs:
        if (not isinstance(path, str) or not path or "\\" in path or ":" in path
                or PurePosixPath(path).is_absolute() or PureWindowsPath(path).drive
                or ".." in path.split("/") or path != str(PurePosixPath(path))
                or chr(0) in path or path == "." or path in seen):
            raise ValueError("noncanonical, absolute, parent or duplicate deliverable path")
        if content is not None and not isinstance(content, bytes):
            raise TypeError("file contents must be exact bytes or None (deletion)")
        seen.add(path)
    return tuple(sorted(pairs))


def _manifest(files: tuple[tuple[str, bytes | None], ...]) -> list[dict[str, Any]]:
    return [{"path": path, "deleted": content is None,
             "sha256": hashlib.sha256(content).hexdigest() if content is not None else None,
             "bytes_base64": base64.b64encode(content).decode("ascii") if content is not None else None}
            for path, content in files]


@dataclass(frozen=True)
class Context:
    """Opaque fixture identities, not independently verified hashes/provenance."""

    task: str
    verification: str
    environment: str | None

    def __post_init__(self) -> None:
        if not self.task or not self.verification:
            raise ValueError("task and verification identities must be explicit")
        if self.environment == "":
            raise ValueError("use None for unknown environment")

    def as_dict(self) -> dict[str, Any]:
        return {"task": self.task, "verification": self.verification,
                "environment": self.environment}


def make_context(task_id: str, task_contract: bytes,
                 verifier_files: Mapping[str, bytes], recipe: Mapping[str, Any],
                 environment: Mapping[str, Any] | None) -> Context:
    """Recipe must declare command/options/revisions/policy/expected IDs.

    Environment fingerprints are fixture-supplied; None explicitly means unknown.
    Complete deliverable/verifier file maps, recipe and environment provenance are
    caller preconditions. Hashing a mapping cannot prove it contains every relevant
    file, recipe option, dependency, configuration or runtime input. This helper
    neither infers missing fields nor authenticates fixture annotations; direct
    Context strings are opaque identities, not verified hashes.
    """
    return Context(
        task=_hash({"task_id": task_id, "visible_contract_sha256": hashlib.sha256(task_contract).hexdigest()}),
        verification=_hash({"files": _manifest(_files(verifier_files)), "recipe": dict(recipe)}),
        environment=_hash(dict(environment)) if environment else None,
    )


@dataclass(frozen=True)
class Candidate:
    implementation: str
    files: tuple[tuple[str, bytes | None], ...]
    sequence: int
    origin: str
    visibility: str = "visible"

    def __post_init__(self) -> None:
        canonical = _files(self.files)
        if canonical != self.files or self.implementation != _hash(_manifest(canonical)):
            raise ValueError("candidate identity does not match canonical bytes")
        if self.sequence < 0 or not self.origin or self.visibility not in {"visible", "hidden"}:
            raise ValueError("invalid candidate event metadata")

    @classmethod
    def retain(cls, files: Mapping[str, bytes | None] | Iterable[tuple[str, bytes | None]],
               sequence: int, origin: str, visibility: str = "visible") -> Candidate:
        canonical = _files(files)
        return cls(_hash(_manifest(canonical)), canonical, sequence, origin, visibility)


@dataclass(frozen=True)
class Observation:
    sequence: int
    origin: str
    implementation: str
    context: Context
    label: str  # green | implementation_counterexample | setup | tool | unknown
    nonce: str
    expected_nonce: str
    report_hash: str
    provenance: str
    observed: bool = False
    authenticated: bool = False
    visibility: str = "visible"
    # Bytes that produced this reading, in make_context() keyword form. Replay recomputes
    # the identity from them: an identity nobody derived from bytes cannot certify.
    derivation: Mapping[str, Any] | None = None
    # What was observable when the reading was taken: the probe that ran, named state
    # assertions, raw output. A green with no witness is `unobserved`, never a pass.
    witness: Mapping[str, Any] | None = None
    # Where the bytes this reading describes actually live. The mechanism takes its own
    # observation from here; a path that does not exist is a missing source, not a pass.
    worktree: str | None = None
    # Where inside `worktree` the candidate's own files were checked out, as a relative
    # prefix ("" or the worktree root when omitted). Declaring it makes the mechanism read
    # the candidate's paths itself and compare their bytes; a candidate whose bytes are not
    # there is refused, no matter how clean the tree looks. Left None, nothing is bound and
    # the report says which claim is still being made.
    candidate_root: str | None = None
    # What the WRITER recorded at the moment the reading was taken: which of the
    # candidate's paths it had checked out (`candidate_paths`, in the candidate's own
    # spelling) and the tree fingerprint it computed over exactly those paths
    # (`observed_tree`, the same manifest hash a Candidate is named by). A record that
    # carries these is checked against them; a record that does not falls back to
    # `candidate_root`, which is only a caller declaration.
    observation_root: str | None = None
    candidate_paths: tuple[str, ...] | None = None
    observed_tree: str | None = None

    def __post_init__(self) -> None:
        if self.sequence < 0 or not self.origin:
            raise ValueError("invalid observation event metadata")
        if self.label not in {"green", "implementation_counterexample", "setup", "tool", "unknown"}:
            raise ValueError("unsupported explicit observation label")
        if self.visibility not in {"visible", "hidden"}:
            raise ValueError("invalid observation visibility")
        if self.derivation is not None:
            if not isinstance(self.derivation, Mapping):
                raise ValueError("derivation must be a make_context() keyword mapping")
            missing = _DERIVATION_KEYS - set(self.derivation)
            if missing:
                raise ValueError(f"derivation missing {sorted(missing)}")
        if self.witness is not None:
            if not isinstance(self.witness, Mapping) or not self.witness.get("probe"):
                raise ValueError("witness must name the probe that produced the reading")
            if not isinstance(self.witness.get("state"), Mapping):
                raise ValueError("witness must carry named state assertions")
            # An empty transcript is legal and means "nothing was readable". Replay turns
            # that into `unobserved`; it must not be confused with a malformed witness.
        if self.worktree is not None and (not isinstance(self.worktree, str) or not self.worktree):
            raise ValueError("worktree must be a non-empty path or None for no source")
        if self.candidate_root is not None:
            root = self.candidate_root
            if not isinstance(root, str):
                raise ValueError("candidate_root must be a worktree-relative prefix or None")
            if root in {".", ""}:
                # The worktree root itself is a legal declaration, spelled the same way.
                object.__setattr__(self, "candidate_root", "")
            elif (".." in PurePosixPath(root).parts or ".." in PureWindowsPath(root).parts
                  or PurePosixPath(root).is_absolute() or PureWindowsPath(root).drive):
                raise ValueError("candidate_root must stay inside the worktree")
        if self.observation_root is not None:
            if not isinstance(self.observation_root, str):
                raise ValueError("observation_root must be a worktree-relative prefix or None")
            inner = self.observation_root
            if inner in {".", ""}:
                object.__setattr__(self, "observation_root", "")
            elif (".." in PurePosixPath(inner).parts or ".." in PureWindowsPath(inner).parts
                  or PurePosixPath(inner).is_absolute() or PureWindowsPath(inner).drive):
                raise ValueError("observation_root must stay inside the worktree")
        if (self.candidate_paths is None) != (self.observed_tree is None):
            raise ValueError("a recorded tree needs both candidate_paths and observed_tree")
        if self.candidate_paths is not None:
            paths = self.candidate_paths
            # A record travels through JSON, which spells a tuple as a list. Refusing the
            # writer's own output would make the record usable only in memory, so any
            # ordered sequence is accepted here and canonicalised once, below.
            if isinstance(paths, (str, bytes)) or not isinstance(paths, Sequence):
                raise ValueError("candidate_paths must be an ordered sequence of paths")
            if not paths or any(not isinstance(p, str) for p in paths):
                raise ValueError("candidate_paths must be a non-empty sequence of paths")
            if tuple(paths) != tuple(sorted(set(paths))) or len(set(paths)) != len(paths):
                raise ValueError("candidate_paths must be sorted and unique")
            object.__setattr__(self, "candidate_paths", tuple(paths))
            # The recorded list is re-checked with the same canonical rule the candidate
            # manifest uses: a record cannot smuggle in an absolute, parent or duplicate
            # path, and the tree hash is recomputed from it rather than believed.
            if _files([(p, b"") for p in paths]) != tuple((p, b"") for p in paths):
                raise ValueError("recorded candidate paths are not canonical")
            if not isinstance(self.observed_tree, str) or len(self.observed_tree) != 64:
                raise ValueError("observed_tree must be a sha256 hex digest")


def tree_fingerprint(files: Mapping[str, bytes | None]
                     | Iterable[tuple[str, bytes | None]]) -> str:
    """The tree fingerprint of a candidate manifest: the identity a Candidate is named by.

    Exposed so the writer computes the same value replay compares against, instead of
    restating the hash rule in the runner and drifting from it.
    """
    return _hash(_manifest(_files(files)))


def record_candidate_tree(root: str, paths: Iterable[str]) -> dict[str, Any]:
    """Read `paths` under `root` NOW and return the record an observation carries.

    This is the writer's half: it takes the tree that is about to run (or just ran), reads
    every path itself, and emits `observation_root` / `candidate_paths` / `observed_tree`.
    The fingerprint therefore comes from bytes on disk, not from the candidate being
    claimed. A path that is absent is recorded as a deletion; a path that cannot be read
    raises, because a record with a hole in it must not look like a complete one.
    """
    ordered = [PurePosixPath(str(p)).as_posix() for p in paths]
    canonical = _files([(p, b"") for p in ordered])
    names = tuple(path for path, _ in canonical)
    if not isinstance(root, str) or not root or not os.path.isdir(root):
        raise ValueError("record_candidate_tree needs an existing directory")
    real_root = os.path.realpath(root)
    contents: dict[str, bytes | None] = {}
    for name in names:
        target = os.path.join(real_root, *name.split("/"))
        if os.path.commonpath([real_root, os.path.realpath(target)]) != real_root:
            raise ValueError(f"recorded path escapes the tree: {name}")
        if not os.path.lexists(target):
            contents[name] = None
            continue
        with open(target, "rb") as handle:
            contents[name] = handle.read()
    return {"observation_root": "", "candidate_paths": names,
            "observed_tree": _hash(_manifest(_files(contents)))}


def replay(candidates: Iterable[Candidate], observations: Iterable[Observation],
           current: Context, cutoff: int,
           current_derivation: Mapping[str, Any] | None = None,
           measure_mode: str | None = None) -> dict[str, Any]:
    """Choose evidence-supported bytes, never a product claim or oracle label.

    All retained bytes are exported for recovery; eligibility alone is cutoff- and
    visibility-filtered. This full audit export is not itself a model prompt.

    `current` is the session's verification key. Like every observation, it must be
    derived from bytes: `current_derivation` is recomputed and compared, and a key that
    nobody derived refuses the whole session. A caller that could fabricate the key could
    decide which observations count as same-key, which is the cross-identity hole one
    level up.
    """
    candidates, observations = tuple(candidates), tuple(observations)
    if cutoff < 0:
        raise ValueError("negative event cutoff")
    # Parsed before any work so a typo refuses the session instead of quietly ranking on
    # the weaker rule the caller thought they were avoiding.
    measure_mode, measure_mode_source = _measure_mode(measure_mode)
    key_problem = None
    if not isinstance(current_derivation, Mapping):
        key_problem = "current-key-not-derived"
    else:
        try:
            key = make_context(**dict(current_derivation))
        except (TypeError, ValueError):
            key_problem = "current-key-derivation-invalid"
        else:
            if key != current:
                key_problem = "current-key-derivation-mismatch"
    sequences = [c.sequence for c in candidates] + [o.sequence for o in observations]
    if len(sequences) != len(set(sequences)):
        raise ValueError("event sequences must be unique across the stream")
    candidates = tuple(sorted(candidates, key=lambda c: c.sequence))
    observations = tuple(sorted(observations, key=lambda o: o.sequence))
    groups: dict[str, list[Candidate]] = {}
    for candidate in candidates:
        groups.setdefault(candidate.implementation, []).append(candidate)
    decisions = []
    for implementation, origins in groups.items():
        available = [c for c in origins if c.sequence <= cutoff and c.visibility == "visible"]
        events = []
        positives = []
        counterexamples = []
        foreign_greens = []
        unobserved_greens = []
        source_refusals: list[str] = []
        binding_refusals: list[str] = []
        # #1750: a refusal that says the reading DID NOT DECIDE is kept apart from a refusal
        # that says the candidate failed. Folding the two into one list is what let a crashed
        # gate read as a verdict against the candidate.
        undecided_refusals: list[str] = []
        contradicted_refusals: list[str] = []
        for event in observations:
            if event.implementation != implementation:
                continue
            reasons = []
            if event.sequence > cutoff:
                reasons.append("future-observation")
            if event.visibility != "visible":
                reasons.append("hidden-observation")
            if not any(c.sequence < event.sequence and c.visibility == "visible" for c in origins):
                reasons.append("candidate-not-yet-visible-at-observation")
            if event.context != current:
                reasons.append("context-key-mismatch")
            if current.environment is None or event.context.environment is None:
                reasons.append("unknown-environment")
            if not event.observed or not event.authenticated:
                reasons.append("unobserved-or-unauthenticated")
            if not event.nonce or event.nonce != event.expected_nonce:
                reasons.append("nonce-mismatch-or-missing")
            if not event.report_hash or not event.provenance:
                reasons.append("missing-report-or-provenance")
            if event.label not in {"green", "implementation_counterexample"}:
                reasons.append("noncertifying-" + event.label)
            # The identity of this reading must come from the bytes that produced it.
            # A caller-declared Context string is opaque; nobody derived it, so it cannot
            # certify a delivery. This is the upstream half of the cross-identity rule.
            derivation = event.derivation
            if not isinstance(derivation, Mapping):
                reasons.append("identity-not-derived-from-bytes")
            else:
                try:
                    recomputed = make_context(**dict(derivation))
                except (TypeError, ValueError):
                    reasons.append("identity-derivation-invalid")
                else:
                    if recomputed != event.context:
                        reasons.append("identity-derivation-mismatch")
            # Is this even the tree holding the bytes under test? Every other gate below
            # asks whether the reading is trustworthy; none asks WHICH bytes were read. When
            # the observation declares where the candidate's files sit inside the worktree,
            # replay opens those paths itself and compares their bytes with the retained
            # candidate. A tree that is clean, honest and full of the wrong version is
            # refused here and cannot be certified by any transcript.
            binding_state = "not-declared"
            binding_record = None
            # Two routes, and they are not the same strength. When the observation carries
            # the WRITER's record (which paths, which tree fingerprint), replay rebuilds the
            # manifest from that record and requires it to name the retained candidate; then
            # it reads those paths. When it only carries `candidate_root`, that root is a
            # caller declaration and the green is named accordingly. The record route is
            # tried first and its failure is not allowed to fall back to the weaker one.
            if event.candidate_paths is not None:
                retained = dict(origins[0].files)
                if event.candidate_paths != tuple(sorted(retained)):
                    # Equality, not coverage: a record naming a subset of the candidate
                    # would clear the tree check (the hash covers every file) while only
                    # the named files were read, and the rest would go unwatched again.
                    binding_state = "record-mismatch"
                    reasons.append("candidate-record-mismatch")
                    binding_record = {"why": "record paths are not the retained candidate's",
                                      "recorded": list(event.candidate_paths),
                                      "retained": sorted(retained)}
                elif event.observed_tree != origins[0].implementation:
                    # The record's own fingerprint names other bytes than the candidate now
                    # being claimed: the run that wrote it read a different tree.
                    binding_state = "record-mismatch"
                    reasons.append("candidate-record-mismatch")
                    binding_record = {"why": "recorded tree is not this candidate",
                                      "recorded_tree": event.observed_tree,
                                      "candidate": origins[0].implementation}
                elif event.worktree is None:
                    binding_state = "record-missing"
                    reasons.append("candidate-record-missing")
                else:
                    where = (os.path.join(event.worktree, event.observation_root)
                             if event.observation_root else event.worktree)
                    binding_state, binding_record = _read_candidate_bytes(retained, where)
                    binding_record = {**(binding_record or {}), "route": "record"}
                    if binding_state == "mismatch":
                        binding_state = "record-mismatch"
                        reasons.append("candidate-record-mismatch")
                    elif binding_state != "bound":
                        binding_state = "record-unavailable"
                        reasons.append("candidate-record-unavailable")
                    else:
                        binding_state = "recorded"
            elif event.candidate_root is not None:
                if event.worktree is None:
                    binding_state = "missing"
                    reasons.append("candidate-binding-missing")
                else:
                    where = (os.path.join(event.worktree, event.candidate_root)
                             if event.candidate_root else event.worktree)
                    binding_state, binding_record = _read_candidate_bytes(origins[0].files, where)
                    if binding_state == "mismatch":
                        # Wrong bytes under a clean tree: the exact case 1003 exists for.
                        # Named separately from a dirty tree, which is an honest read.
                        reasons.append("candidate-worktree-mismatch")
                    elif binding_state != "bound":
                        # Could not read the candidate's paths at all: nothing established.
                        reasons.append("candidate-binding-unavailable")
            # A green must also carry what was observable when the reading was taken.
            # No witness is neither a failure nor a pass: it is `unobserved`, so it can
            # neither certify nor break a tie. A contradicted witness is a rejection.
            # The caller's `state` is a CLAIM, not evidence.
            #
            # And `raw` is a claim too. When the recipe names the command that produces the
            # observable, replay runs that command itself over the worktree and compares the
            # result with the transcript it was handed. Agreement makes the transcript a
            # faithful reading; disagreement means at least one of the two did not come from
            # that worktree and neither may certify. Where no source is named, the verdict
            # still comes from the transcript alone and the report says exactly that.
            witness = event.witness
            witness_state = "absent"
            source_state = "not-declared"
            source_record = None
            if isinstance(witness, Mapping):
                recipe = (derivation or {}).get("recipe", {})
                required_obs = recipe.get("required_observations") or []
                specs = recipe.get("observable_specs") or {}
                raw = witness.get("raw") or ""
                claims = witness.get("state") or {}
                sourced = [(name, specs[name]) for name in required_obs
                           if isinstance(specs, Mapping)
                           and isinstance(specs.get(name), Mapping)
                           and specs[name].get("command") is not None]
                if sourced:
                    _, source_spec = sourced[0]
                    if event.worktree is None:
                        # The recipe says this observable comes from a command over the
                        # worktree; with no worktree the chain cannot be taken at all.
                        source_state = "missing"
                        witness_state = "source-missing"
                        reasons.append("witness-source-missing")
                    else:
                        source_state, source_record = _run_source(source_spec, event.worktree)
                        if source_state == "observed":
                            # Both sides go through the SAME declared masking, so the spans the
                            # recipe calls meaningless are ignored on the recording and on the
                            # re-run alike, and every other byte is still compared line for
                            # line. Without a declaration `masked` is `lines`, so the old rule
                            # is byte-for-byte preserved.
                            recorded = _mask_lines(_normalise_lines(raw),
                                                   _unstable_masks(source_spec)[0])[0]
                            if recorded != source_record["masked"]:
                                # Two readings of one worktree disagree. Neither certifies,
                                # and the refusal names the chain, not the old witness rule.
                                source_state = "mismatch"
                                witness_state = "source-mismatch"
                                reasons.append("witness-source-mismatch")
                            elif source_record["reading"] == "contradicts":
                                # Our own reading says the required state does not hold.
                                source_state = "matched"
                                witness_state = "contradicted"
                                reasons.append("witness-source-contradicts-change")
                            elif source_record["reading"] == "undecided":
                                # #1750: the command ran and printed no verdict at all (a
                                # crashed gate: no pass token, and no declared fail token
                                # either). Nothing about the candidate was established.
                                # This used to be reported as `contradicted`, i.e. as a
                                # verdict against the candidate; CONTRACT.md says an
                                # unknown cause is neither green nor a counterexample.
                                source_state = "matched"
                                witness_state = "undecided"
                                reasons.append("witness-undecided")
                            elif any(claims.get(n) is not True for n in required_obs):
                                source_state = "matched"
                                witness_state = "incomplete"
                                reasons.append("witness-missing-required-observables")
                            else:
                                source_state = "matched"
                                witness_state = "consistent"
                        elif source_state == "not_a_repository":
                            # No checkout, so there is no change state to read: nothing was
                            # established either way, and a green stays unobserved.
                            source_state = "empty"
                            witness_state = "unreadable"
                        elif source_state == "timed_out":
                            witness_state = "source-timeout"
                            reasons.append("witness-source-timeout")
                        elif source_state == "unsupported":
                            witness_state = "source-unsupported"
                            reasons.append("witness-source-unsupported")
                        else:
                            # No usable path, no command, non-zero exit, unreadable output:
                            # the mechanism could not take the reading it must take.
                            source_state = "unavailable"
                            witness_state = "source-unavailable"
                            reasons.append("witness-source-unavailable")
                if source_state == "not-declared":
                    # No source declared: fall back to recomputing the claim from the
                    # transcript, which at least catches a claim that contradicts it.
                    if not raw:
                        # Nothing to check the claim against. This withholds the green (it
                        # cannot certify) without pretending it failed: `unobserved`.
                        witness_state = "unreadable"
                    else:
                        derived, unevaluable = _derive_observables(required_obs, specs, raw)
                        if unevaluable:
                            witness_state = "unverifiable"
                            reasons.append("witness-unverifiable")
                        elif any(value is not True for value in derived.values()):
                            # The transcript itself says the required state does not hold.
                            witness_state = "contradicted"
                            reasons.append("witness-contradicts-change")
                        elif any(claims.get(n) is not True for n in required_obs):
                            # Transcript is clean but the caller did not affirm it.
                            witness_state = "incomplete"
                            reasons.append("witness-missing-required-observables")
                        else:
                            witness_state = "consistent"
            accepted = not reasons
            for reason in reasons:
                if reason in ("witness-source-contradicts-change",
                              "witness-contradicts-change"):
                    # #1750/#1765: these two ARE statements about the candidate -- a reading
                    # was taken and said the required state does not hold. They are kept
                    # apart from the chain failures below, which say nothing about the code.
                    #
                    # There are two routes to that verdict and BOTH must land here. The
                    # sourced route re-runs the recipe's declared command and reads its
                    # stdout; the unsourced route recomputes the observable from the
                    # transcript in-process, where the negative is the recipe's declared
                    # `absent` tokens. #1750 bucketed only the first, so a counterexample
                    # that arrived without a declared command was reported by
                    # `verdict_on_code` as `not-established` -- "no reading decided" --
                    # while the very same receipt's `reading_states` said `contradicts`.
                    # The receipt contradicted itself, in the field added to stop exactly
                    # this collapse.
                    contradicted_refusals.append(reason)
                elif reason.startswith("witness-source-"):
                    source_refusals.append(reason)
                elif reason == "witness-undecided":
                    undecided_refusals.append(reason)
                elif reason.startswith("candidate-"):
                    binding_refusals.append(reason)
            if accepted and event.label == "green" and witness_state == "consistent":
                positives.append(event.origin)
            elif accepted and event.label == "green":
                # Green, every other gate cleared, but nothing observable accompanied it.
                # Withheld from certification and from tie-breaking, and not counted as a
                # failure: the reading is real, its meaning is unestablished.
                unobserved_greens.append(event.origin)
            if accepted and event.label == "implementation_counterexample":
                counterexamples.append(event.origin)
            if (not accepted and event.label == "green"
                    and reasons == ["context-key-mismatch"]):
                # A green that cleared every gate except the verification key. It cannot
                # support this session's delivery, but it does prove another identity.
                foreign_greens.append(event.origin)
            events.append({"sequence": event.sequence, "origin": event.origin,
                           "label": event.label, "context": event.context.as_dict(),
                           "nonce": event.nonce, "expected_nonce": event.expected_nonce,
                           "report_hash": event.report_hash, "provenance": event.provenance,
                           "observed": event.observed, "authenticated": event.authenticated,
                           "visibility": event.visibility, "accepted": accepted,
                           "witness_state": witness_state, "source_state": source_state,
                           "reading_state": _reading_state(witness_state),
                           "reading": (source_record or {}).get("reading"),
                           "source": source_record, "binding_state": binding_state,
                           "binding": binding_record, "reject_reasons": reasons})
        reasons = []
        if not available:
            reasons.append("candidate-not-visible-by-cutoff")
        if not positives:
            reasons.append("no-current-key-positive")
        if counterexamples:
            reasons.append("sticky-same-key-counterexample")
        # The comparable quantity. Two rules live here and the session says which it used.
        #
        # `task-side` (default): the number is produced by a meter the RECIPE names and that
        # runs outside the candidate's tree, writing to a sink replay creates and reads. The
        # candidate's own stdout is recorded but never parsed -- printing the line changes
        # nothing (#1075 proved that under the old rule it decided the delivery).
        #
        # `legacy`: 1058's rule, kept reachable so the closure can be re-opened on purpose
        # and so a run can state which reading it stands on. It reads the first
        # prefix-shaped line of replay's own source command, which is exactly the hole.
        columns, meter, cross = (), None, None
        for event in observations:
            if event.implementation != implementation:
                continue
            recipe = (event.derivation or {}).get("recipe")
            if isinstance(recipe, Mapping):
                columns, meter, cross = _measure_meter(
                    recipe.get("observable_specs") or {},
                    recipe.get("required_observations") or [])
            break
        measured, measured_from, measure_state = None, None, "not-declared"
        # The second reading is its own chain and says so: `not-declared` (this recipe asked
        # for no cross-shape reading), `agreed`, `disagreement`, or a failure named after
        # what could not be taken. A candidate is never described as cross-checked when the
        # recipe declared no cross meter.
        cross_state, cross_record, cross_values = "not-declared", None, None
        variant_state = "not-declared"
        measure_record, injections = None, []
        measure_refusals: list[str] = []
        if columns:
            if measure_mode == "legacy":
                measure_state = "legacy"
                for record in events:
                    source = record.get("source") or {}
                    lines = source.get("lines")
                    if record["accepted"] and record["label"] == "green" and isinstance(lines, list):
                        values = _measure_values(columns, lines)
                        if any(value is not None for value in values):
                            measured, measured_from = values, record["origin"]
                            break
            else:
                # Fail closed: a declared quantity with no task-side meter has no reading.
                # Guessing at the transcript here would silently restore the old rule.
                problem = ("measure-without-task-side-meter" if meter is None
                           else None)
                trees = {o.origin: o.worktree for o in observations
                         if o.implementation == implementation}
                where = None
                for record in events:
                    if record["accepted"] and record["label"] == "green":
                        where = (record.get("source") or {}).get("cwd") or trees.get(record["origin"])
                        break
                if problem is None:
                    problem = (_meter_problem(meter, where) if where
                               else "measure-meter-no-worktree")
                    if problem is None and not os.path.isdir(where):
                        problem = "measure-meter-no-worktree"
                if problem is not None:
                    measure_state = "refused"
                    measure_refusals.append(problem)
                    reasons.append(problem)
                else:
                    for record in events:
                        if not (record["accepted"] and record["label"] == "green"):
                            continue
                        where = (record.get("source") or {}).get("cwd") or where
                        state, run = _run_meter(meter, where, columns)
                        if state != "observed":
                            measure_state = state
                            measure_record = run
                            measure_refusals.append("measure-meter-" + state)
                            reasons.append("measure-meter-" + state)
                            break
                        injections.extend({**item, "origin": record["origin"]}
                                          for item in run["injections"])
                        values = _measure_values(columns, run["lines"])
                        if any(value is not None for value in values):
                            if cross is not None:
                                # #1106: a delivered file can be right for the asker it
                                # recognises and wrong for everyone else, and that is
                                # invisible to any single meter. Take the second reading
                                # from an instrument of a different shape and require the
                                # two numbers to be the same number. A disagreement is
                                # refused, never averaged away.
                                (cross_values, cross_state, cross_record,
                                 cross_reason) = _cross_reading(cross, where, columns, values)
                                if cross_reason is not None:
                                    measure_state = "cross-refused"
                                    measure_refusals.append(cross_reason)
                                    reasons.append(cross_reason)
                                    break
                                # #1148: the two readings above agree, but both meters
                                # have names the recipe wrote down, so a delivered file
                                # can recognise them and be right only for them. Re-read
                                # the same instrument under identities no recipe can
                                # contain. Declared agreement with undeclared identities
                                # disagreeing means the reading is about the asker.
                                (_, variant_state, variant_record,
                                 variant_reason) = _variant_reading(cross, where, columns,
                                                                    values)
                                if variant_record is not None:
                                    cross_record = {**(cross_record or {}),
                                                    **variant_record}
                                if variant_reason is not None:
                                    measure_state = "cross-refused"
                                    measure_refusals.append(variant_reason)
                                    reasons.append(variant_reason)
                                    break
                            measured, measured_from = values, record["origin"]
                            measure_state = "observed"
                            measure_record = {k: v for k, v in run.items()
                                              if k not in {"echo", "lines"}}
                            break
                    else:
                        # The meter answered, every green was measured, and none carried a
                        # readable component: unmeasurable, not worst. It keeps the old
                        # earliest-first position among the unmeasurable.
                        measure_state = "unmeasured"
        decisions.append({"implementation": implementation, "eligible": not reasons,
                          "measure": list(measured) if measured is not None else None,
                          "measure_columns": [name for name, _ in columns],
                          "measure_from": measured_from,
                          "measure_state": measure_state,
                          "measure_refusals": sorted(set(measure_refusals)),
                          "measure_injections": injections,
                          "measure_meter": measure_record,
                          "measure_cross_state": cross_state,
                          "measure_cross_values": (list(cross_values)
                                                   if cross_values is not None else None),
                          "measure_cross_meter": cross_record,
                          "measure_cross_variant_state": variant_state,
                          "reject_reasons": reasons, "positive_events": positives,
                          "counterexample_events": counterexamples,
                          "foreign_green_events": foreign_greens,
                          "unobserved_green_events": unobserved_greens,
                          "source_refusals": sorted(set(source_refusals)),
                          "undecided_refusals": sorted(set(undecided_refusals)),
                          "contradicted_refusals": sorted(set(contradicted_refusals)),
                          "binding_refusals": sorted(set(binding_refusals)),
                          "observations": events,
                          "first_available_sequence": min((c.sequence for c in available), default=None)})
    eligible = [d for d in decisions if d["eligible"]]
    # Rank order changed by 1058, and only here: a comparable quantity, when the recipe
    # declares one, decides between eligible candidates; a tie goes to the LATEST visible
    # generation, i.e. the tree the user would get anyway. Without a declared measure the
    # old rule stands unchanged (earliest first), so nothing about 1043's arms moves.
    # An eligible candidate with no readable component cannot rank above one that has it;
    # it keeps the old (earliest) position among the unmeasurable ones.
    comparable_log = []
    measured = [d for d in eligible
                if d["measure"] is not None and all(v is not None for v in d["measure"])]
    if measured:
        measured.sort(key=lambda d: (tuple(-v for v in d["measure"]),
                                     -(d["first_available_sequence"] or 0),
                                     d["implementation"]))
        unmeasured = [d for d in eligible if d not in measured]
        unmeasured.sort(key=lambda d: (d["first_available_sequence"], d["implementation"]))
        eligible = measured + unmeasured
        comparable_log = [{"implementation": d["implementation"], "measure": d["measure"],
                           "measured": d in measured, "rank": index}
                          for index, d in enumerate(eligible)]
    else:
        eligible = sorted(eligible,
                          key=lambda d: (d["first_available_sequence"], d["implementation"]))
        comparable_log = [{"implementation": d["implementation"], "measure": d["measure"],
                           "measured": False, "rank": index}
                          for index, d in enumerate(eligible)]
    # Cross-identity greens are not comparable evidence: two greens certified under two
    # different verification identities cannot break a tie against each other. If the
    # current key supports a candidate while another key independently supports a
    # different one, the replay refuses rather than picking one.
    foreign = [d["implementation"] for d in decisions
               if d["foreign_green_events"] and not d["eligible"]]
    cross_identity = bool(eligible) and bool(foreign)
    retained = [{"implementation": c.implementation, "sequence": c.sequence,
                 "origin": c.origin, "visibility": c.visibility, "files": _manifest(c.files)}
                for c in candidates]
    orphan_observations = [{**asdict(o),
                            "reject_reasons": ["implementation-not-retained"]}
                           for o in observations if o.implementation not in groups]
    delivered = (eligible[0]["implementation"]
                 if eligible and not cross_identity and key_problem is None else None)
    # Third state: greens withheld only because no observable state accompanied them.
    unobserved = {d["implementation"]: d["unobserved_green_events"] for d in decisions
                  if d["unobserved_green_events"]}
    # A green refused because the mechanism could not confirm where its transcript came
    # from is refused for THAT reason, named at the top level, not folded into the generic
    # "no positive". A mismatch and an unavailable source both mean the chain failed.
    source_blocked = sorted({reason for d in decisions for reason in d["source_refusals"]})
    # Wrong bytes in a clean tree is the deepest failure here: no transcript, however
    # honest, says anything about a delivery whose own files were not the ones read. It is
    # named ahead of the source and generic refusals for exactly that reason.
    binding_blocked = sorted({reason for d in decisions for reason in d["binding_refusals"]})
    # The comparable quantity's own failures are named at the top level too. A session that
    # ranks on nothing because the meter was refused must not read like a session that
    # simply had no positive: the two call for different fixes.
    measure_blocked = sorted({reason for d in decisions for reason in d["measure_refusals"]})
    # #1750: a reading that did not decide. Kept ahead of the generic "no positive" because
    # the two call for completely different actions: one means the harness could not take a
    # reading, the other means every reading it took said the candidate failed (or none was
    # taken at all). Neither delivers, and this one is NOT a statement about the candidate.
    undecided_blocked = sorted({reason for d in decisions
                                for reason in d["undecided_refusals"]})
    # A reading that said FAIL is the ONLY refusal that is a verdict on the code (#1750).
    contradicted_blocked = sorted({reason for d in decisions
                                   for reason in d["contradicted_refusals"]})
    if delivered is not None:
        status, refusal = "supported", []
    elif key_problem is not None:
        status, refusal = "unverified", [key_problem]
    elif binding_blocked:
        status, refusal = "unverified", binding_blocked + (["no-current-key-positive"] if not eligible else [])
    elif measure_blocked:
        status, refusal = "unverified", measure_blocked + (["no-current-key-positive"] if not eligible else [])
    elif cross_identity:
        status, refusal = "unverified", ["cross-identity-evidence"]
    elif contradicted_blocked:
        # `unverified` + this reason = "your code failed". Kept ahead of the chain failures
        # so the two are never reported under one word (#1750).
        status, refusal = "unverified", contradicted_blocked + (["no-current-key-positive"] if not eligible else [])
    elif source_blocked:
        # Status vocabulary is left exactly as #1002 pinned it; what separates "the code
        # failed" from "the evidence failed" is `verdict_on_code` below, plus the two
        # refusal lists. Changing the status word here would have moved a pinned
        # behaviour for readability, which is the wrong trade.
        status, refusal = "unverified", source_blocked + (["no-current-key-positive"] if not eligible else [])
    elif undecided_blocked:
        status, refusal = "undecided", undecided_blocked + (["no-current-key-positive"] if not eligible else [])
    elif unobserved:
        status, refusal = "unobserved", ["unobserved-evidence"]
    else:
        status, refusal = "unverified", (["no-current-key-positive"] if not eligible else [])
    # Which candidates were actually bound to bytes on disk, and under which claim the
    # rest of the verdict stands. A `supported` with no bound candidate still only means
    # "the witness agrees with the worktree"; the stronger claim is earned per candidate.
    bound_candidates = sorted({d["implementation"] for d in decisions
                               if any(e["binding_state"] in {"bound", "recorded"}
                                      and e["accepted"] for e in d["observations"])})
    recorded_candidates = sorted(
        {d["implementation"] for d in decisions
         if any(e["binding_state"] == "recorded" and e["accepted"] for e in d["observations"])})
    if recorded_candidates:
        verdict_claim = "candidate-bytes-recorded"
    elif bound_candidates:
        verdict_claim = "candidate-bytes-declared"
    else:
        verdict_claim = "witness-matches-worktree"
    return {"cutoff": cutoff, "current_context": current.as_dict(),
            "selected_implementation": delivered,
            "bound_candidates": bound_candidates,
            "recorded_candidates": recorded_candidates,
            "verdict_claim": verdict_claim,
            "current_key_derived": key_problem is None,
            "current_key_problem": key_problem,
            "status": status,
            # #1750: the three cells, stated at the top level so a caller never has to
            # reconstruct them from `witness_state`. `contradicted_by_the_reading` means a
            # reading was taken and said the candidate failed; `nothing_established` means
            # no reading decided anything (a crashed gate, a missing command, an empty
            # verdict). Neither delivers. Only the first is a statement about the code.
            "reading_states": {d["implementation"]: _reading_state(
                                   next((e["witness_state"] for e in d["observations"]
                                         if e["witness_state"] != "absent"), "absent"))
                               for d in decisions},
            "undecided_refusals": undecided_blocked,
            "product_claim_granted": False,
            "cross_identity_greens": foreign,
            "unobserved_greens": sorted(unobserved),
            "refusal_reasons": refusal,
            # #1750: the single word a receipt needs. It answers "is this a verdict on the
            # code, or on the evidence?" and is the field a caller should read first --
            # `unverified` alone used to cover both, so a crashed gate and a failing
            # candidate were indistinguishable without re-deriving it from the reason
            # strings.
            # Order matters: a session that DELIVERED has a verdict on the delivered code,
            # even when it also refused some other revision (that refusal belongs to
            # `contradicted_refusals`, not to the delivery). Reporting "failed" beside a
            # delivery would be the same collapse this ticket is fixing, inverted.
            "verdict_on_code": ("passed" if delivered is not None else
                                "failed" if contradicted_blocked else
                                "not-established"),
            "contradicted_refusals": contradicted_blocked,
            "tie_rule": "earliest visible candidate generation sequence, then implementation hash",
            "rank_rule": ("declared comparable measure (higher wins) over readable candidates, "
                          "then latest visible generation on an exact tie; candidates with an "
                          "unreadable component are ranked after, earliest first"),
            # Which rule read the quantity, who chose it, and which candidates carried a
            # reading at all. A run that says `legacy` is saying it stood on the hole.
            "measure_mode": measure_mode,
            "measure_mode_source": measure_mode_source,
            "measure_states": {d["implementation"]: d["measure_state"] for d in decisions},
            # Which candidates got a SECOND reading from a differently-shaped caller, and
            # what it said. `not-declared` is not agreement; it means this session took one
            # reading and cannot speak to the #1106 failure shape at all.
            "measure_cross_states": {d["implementation"]: d["measure_cross_state"]
                                     for d in decisions},
            "measure_cross_declared": any(d["measure_cross_state"] != "not-declared"
                                          for d in decisions),
            # #1148: which candidates were re-read under caller identities the recipe
            # cannot name. `not-declared` is not invariance -- it says this session took
            # only the declared readings and cannot speak to #1125's W4 escape.
            "measure_shape_states": {d["implementation"]: d["measure_cross_variant_state"]
                                     for d in decisions},
            "measure_shape_declared": any(
                d["measure_cross_variant_state"] != "not-declared" for d in decisions),
            "measure_injections": {d["implementation"]: d["measure_injections"]
                                   for d in decisions if d["measure_injections"]},
            "measure_refusals": sorted({r for d in decisions for r in d["measure_refusals"]}),
            "measure_columns": ([name for name in (eligible[0]["measure_columns"] if eligible else [])]
                                or [name for name in (
                                    next((d["measure_columns"] for d in decisions
                                          if d["measure_columns"]), []))]),
            "comparable_log": comparable_log,
            "retained_ids": sorted(groups), "retained": retained,
            "candidates": decisions, "orphan_observations": orphan_observations,
            "limits": "offline explicit-label replay; not authentication, product claim or oracle correctness",
            "provenance_preconditions": [
                "caller supplies complete deliverable/verifier file maps and recipe/environment provenance",
                "hashing caller mappings does not establish their completeness or authenticity",
                "Context strings are opaque identities, not independently verified hashes",
                "observed/authenticated flags are explicit fixture annotations, not replay authentication",
                "unknown historical environment remains None and cannot support certification",
                "cross-identity refusal compares caller-supplied identities only; a caller that stamps one key's green under another key's identity is invisible here and must be caught upstream by deriving identities from real bytes",
                "observation identities are recomputed from caller-supplied derivation bytes; completeness of those bytes is still a caller precondition",
                "witness consistency is checked against the recipe's required_observations, which the caller names; the replay cannot tell whether the named observable is the one that decides correctness",
                "each required observable is recomputed from witness.raw using the recipe's observable_specs; the caller's state mapping is a claim to be checked, not evidence",
                "when the recipe names the command that produces a required observable, replay runs that command itself over the observation's worktree and accepts the transcript only if its lines match replay's own reading; the verdict then comes from replay's reading, never from the caller's",
                "the observed command, working directory, exit code and wall clock are recorded per event so the reading can be re-taken and disputed",
                "a source that cannot be read (no command, no worktree, timeout, over-large or non-utf8 output) is refused as witness-source-*; a source that reads nothing (empty output, not a repository) leaves the green unobserved rather than rejected",
                "a non-zero exit is a reading only when its own stdout contains a token the recipe declares in `contradicted_by` (or an `absent` token); that case is a refusal of the candidate. A non-zero exit without such a token is `failed` (no reading), never a green and never a verdict on the code",
                "`verdict_on_code` is `failed` only when a reading named the candidate's failure; `not-established` covers every case where no reading decided (crashed command, missing command, empty verdict, timeout). `status` is left as it was for the chain failures it already named, so `verdict_on_code` plus `contradicted_refusals`/`source_refusals` is what separates a bad candidate from bad evidence",
                "a reading that carries neither the declared pass token nor a declared negative is `undecided`: the green is withheld and the candidate is not described as having failed. A positive-only `equals` spec cannot produce `contradicts`, because `the pass token was not printed` is not evidence that the required state is false",
                "when an observation declares `candidate_root`, replay opens the candidate's own paths under that prefix and compares every file's sha256 with the retained candidate bytes; a green whose tree holds other bytes is refused as candidate-worktree-mismatch regardless of how clean that tree reads",
                "binding proves the tree held the candidate bytes at the moment replay looked; it cannot prove it held them while the recorded run executed, so a tree rewritten between run and replay is still invisible. Without a declared candidate_root, replay still cannot prove the worktree path it was given holds the bytes under test at all",
                "binding reads only the paths in the candidate manifest; files the candidate does not name (build outputs, caches, injected site-packages) can still differ from whatever produced the transcript",
                "without `candidate_root` nothing is bound: such a verdict still only claims the witness matches the worktree, and the report says so via verdict_claim rather than silently upgrading the claim",
                "the declared candidate_root is a caller input; a caller pointing it at a copy that happens to match the candidate satisfies binding without the run having used those bytes. Such a green is reported as candidate-bytes-declared, never as candidate-bytes-recorded",
                "when the observation carries candidate_paths and observed_tree, the WRITER's own record is checked instead: replay rebuilds the candidate's manifest over exactly the recorded paths and requires its hash to equal observed_tree (candidate-record-mismatch otherwise), then reads those paths under observation_root and refuses a tree that holds other bytes",
                "a record whose tree fingerprint disagrees with the retained candidate is refused (candidate-record-mismatch): the bytes the run used were not the bytes now being claimed, back to the moment the writer took the reading",
                "a record with candidate_paths or observed_tree missing, malformed or unreadable is refused as candidate-record-*, never silently downgraded to the weaker declaration claim; a verdict only names candidate-bytes-recorded when at least one green was accepted against a writer record",
                "the fingerprint is computed by the writer itself, so a writer that records a fingerprint for bytes it is not running still passes: this closes the caller-declared-copy hole, not the writer-is-honest hole. A tree rewritten after the record was written is still invisible to replay",
                "`bench/run_task.py` records `gated_tree` from the copy the gate just ran, over its snapshot of the repository plus every produced change. Files that snapshot skips (binary, undecodable, cache artifacts) and anything outside the worktree are not in the record, so they can still differ between the run and the replay without being seen",
                "the recorded path list is chosen by the runner, not by replay: the record is only as complete as that list, and a runner that names too few paths produces a record that is complete-looking but narrow",
                "the recorded tree proves the bytes at the replay worktree equal the bytes the runner read; the byte claim sits one level below, so a caller pointing replay at a copy of that tree is consistent with the record by construction",
                "replay still cannot prove the declared command is the one that decides correctness; that remains a caller precondition",
                "the transcript's agreement only shows it was produced by a reading of that same worktree, not by the candidate bytes: a feeder with write access to the worktree can still make both readings dirty. What is ruled out is claiming a clean worktree that is not clean. With candidate_root declared, wrong bytes are separately ruled out; a feeder that also writes the candidate's own files back is not",
                "an exit code with no witness is reported as unobserved, never as a pass and never as a failure",
            ]}
