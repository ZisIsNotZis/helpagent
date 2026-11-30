#!/usr/bin/env python3
"""A second opinion on a delivered repo: boundary probes derived from the request's own words.

The grader green-lights a delivery by running the repository's OWN frozen tests
(``bench/run_task.py`` -> ``_report_gate``). Those tests are written against the happy path, so
a delivery can satisfy every one of them and still break a sentence the request stated in plain
language. That gap is not hypothetical: in ``real-1`` the harness arm passed ``6/6`` frozen
tests with ``slugify`` returning ``-intro-``, because no frozen test feeds a padded title.

This script closes the gap without trusting the delivery: it reads the request/criteria text,
derives from it assertions the repository's tests never made, and runs them against a copy of
the delivered tree. Model-agnostic, offline, and blind to the run's trajectory.

    python3 bench/checks/boundary_probe.py --criteria .scratch/requests/pair_criteria.txt \
        --repo .scratch/same-flash-pair/real-1/harness/grade/repo
    python3 bench/checks/boundary_probe.py --criteria ... --repo ... --print-probes

What it derives, per criteria line naming both a target and a checkable claim:

* ``golden``    - a stated ``<input> 得 <output>`` pair becomes an exact assertion;
* ``invariant`` - ``首尾不能有 <X>`` / ``no leading|trailing|surrounding <X>`` becomes a property,
                  asserted only on the ends the sentence actually names: ``首尾``/``surrounding``
                  means both ends, ``leading`` only the start, ``trailing`` only the end.

What a sentence does NOT say is never asserted. An earlier revision of this file turned every
invariant into "starts with X" AND "ends with X", and added a ``stability`` probe ("padding is
not content") that the request never asked for. Both were rejections on unstated rules: on the
``pair`` request (``"Intro" -> ``intro``, *the result may not begin or end with a dash*) a fully
correct ``title.lower().replace(" ", "-").strip("-")`` was marked red for returning ``intro-``
on a padded input. A probe may only veto what the request wrote down; anything inferred is a
note, never a failing assertion.

A line that supports no probe is REPORTED, not dropped: a silently vanishing probe that still
looks green is the failure mode this whole file exists to prevent.

The probes run as ``tests/test_zz_boundary_probe.py`` inside a ``mkdtemp`` copy, so neither the
working tree nor the frozen tests are touched and the frozen ``n_tests`` cannot move.

Exit codes: 0 every derived probe passed; 1 at least one probe failed; 2 nothing could be
derived or executed.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree

# --- reading the request ---------------------------------------------------------------

TARGET = re.compile(r"([A-Za-z0-9_./-]+\.py)\s*的\s*([A-Za-z_]\w*)")
# An input side may be quoted ("Hello World") or a bare container literal ([1, 2]).
QUOTED = r'"([^"]*)"|\'([^\']*)\''
CONTAINER = r"(\[[^\]]*\]|\([^)]*\))"
GOLDEN = re.compile(rf"(?:{QUOTED}|{CONTAINER})\s*得\s*([^\s，,。；;、（）()\[\]「」“”\"'、]+)")
INVARIANT_ZH = re.compile(r"首尾不能有\s*([^\s，,。；;、（）()\[\]\"'、]+)")
# Direction is kept, not dropped: "no leading dash" says nothing about the end of the string.
INVARIANT_EN = re.compile(r"no\s+(surrounding|leading|trailing)\s+([A-Za-z _-]+?)(?=[,.;]|$)", re.I)
SIDES = {"首尾": ("start", "end"), "surrounding": ("start", "end"),
         "leading": ("start",), "trailing": ("end",)}

# The characters a request can name, in the languages it is written in. A word that is not here
# is not guessed at: the line is reported as underivable instead of being silently skipped.
FORBIDDEN = {
    "连字符": "-", "横线": "-", "短横线": "-", "dash": "-", "dashes": "-",
    "hyphen": "-", "hyphens": "-",
    "空格": " ", "空白": " ", "space": " ", "spaces": " ",
    "whitespace": " ", "blank": " ",
}


def forbidden_char(words: str) -> str | None:
    key = words.strip().rstrip("。，,.;；、").strip().lower().rstrip("s")
    return FORBIDDEN.get(key)


def literal(raw: str) -> str | None:
    """The Python source for a stated input, or None if it is not a literal we can trust.

    A request writes its inputs the way a person would: ``"Hello World"`` quoted, ``[1, 2]``
    bare. Bare text is therefore read as the string it looks like, but text that begins like an
    unfinished container or quote is refused rather than guessed at.
    """
    raw = raw.strip()
    if not raw:
        return None
    try:
        value = ast.literal_eval(raw)
    except (SyntaxError, ValueError):
        if raw[0] in "[({'\"":
            return None
        value = raw
    if isinstance(value, (str, int, float, bool, list, tuple, dict)):
        return repr(value)
    return None


def expected(raw: str) -> str:
    """The Python source for a stated output: ``1.5`` is a number, ``hello-world`` is a string."""
    raw = raw.strip()
    try:
        value = ast.literal_eval(raw)
    except (SyntaxError, ValueError):
        return repr(raw)
    if isinstance(value, (str, int, float, bool, list, tuple, dict)):
        return repr(value)
    return repr(raw)


def derive(criteria_text: str) -> tuple[list[dict], list[str]]:
    """Probes the request supports, plus one note per line that supports none."""
    probes: list[dict] = []
    notes: list[str] = []
    for lineno, line in enumerate(criteria_text.splitlines(), start=1):
        if not line.strip():
            continue
        targets = TARGET.findall(line)
        goldens = [(a or b or c, want) for a, b, c, want in GOLDEN.findall(line)]
        zh = INVARIANT_ZH.search(line)
        en = INVARIANT_EN.search(line) if not zh else None
        if zh:
            words, sides = zh.group(1), SIDES["首尾"]
        elif en:
            words, sides = en.group(2), SIDES[en.group(1).lower()]
        else:
            words, sides = "", ()
        char = forbidden_char(words) if words else None
        if not targets:
            notes.append(f"line {lineno}: no '<path>.py 的 <func>' target, nothing derivable")
            continue
        if not goldens and char is None:
            notes.append(f"line {lineno}: no literal input/output pair and no known invariant, "
                         f"nothing derivable")
            continue
        if words and char is None:
            notes.append(f"line {lineno}: invariant names an unknown character "
                         f"{words!r}; not guessed at")
        for rel, func in targets:
            module = rel[:-3].replace("/", ".")
            if not re.match(r"^[A-Za-z_][\w.]*$", module or ""):
                notes.append(f"line {lineno}: {rel!r} is not an importable module path")
                continue
            usable: list[str] = []
            for raw, want in goldens:
                src = literal(raw)
                if src is None:
                    notes.append(f"line {lineno}: input {raw!r} is not a string or container "
                                 f"literal; not evaluated")
                    continue
                probes.append({
                    "id": f"golden:{func}:{len(usable)}", "kind": "golden", "module": module,
                    "func": func, "input": src, "expected": expected(want),
                    "detail": f"{func}({src}) == {want}, as the request states",
                })
                usable.append(src)
            if char is None:
                continue
            for i, src in enumerate(usable):
                if src[0] not in "'\"":
                    notes.append(f"line {lineno}: {func} is stated on {src}, which has no ends "
                                 f"to pad; the invariant is asserted on the string inputs only")
                    continue
                padded = f'"  " + {src} + "  "'
                probes.append({
                    "id": f"invariant:{func}:padded:{i}", "kind": "invariant", "module": module,
                    "func": func, "input": padded, "forbidden": char, "sides": list(sides),
                    "detail": f"padding {src} with spaces yields no "
                              f"{' or '.join(sides)} {char!r}: only the ends the request names",
                })
    return probes, notes
def probe_source(probes: list[dict]) -> str:
    imports: dict[str, set[str]] = {}
    for p in probes:
        imports.setdefault(p["module"], set()).add(p["func"])
    lines = ["import sys", "from pathlib import Path", "",
             "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))", ""]
    for module in sorted(imports):
        lines.append(f"from {module} import {', '.join(sorted(imports[module]))}")
    for p in probes:
        name = "test_" + re.sub(r"[^A-Za-z0-9]+", "_", p["id"])
        lines += ["", "", f"def {name}():", f"    # {p['detail']}"]
        if p["kind"] == "golden":
            lines.append(f"    assert {p['func']}({p['input']}) == {p['expected']}")
        elif p["kind"] == "invariant":
            ch = p["forbidden"]
            lines.append(f"    out = {p['func']}({p['input']})")
            for side in p["sides"]:
                method = "startswith" if side == "start" else "endswith"
                lines.append(f'    assert not out.{method}({ch!r}), ' + repr(side + " ")
                             + f' + {ch!r} + ": " + repr(out)')
    return "\n".join(lines) + "\n"


def collect(report: Path, proc: subprocess.CompletedProcess) -> dict:
    """Passed/failed probe ids: from the report when it exists, never from exit status alone."""
    passed: list[str] = []
    failed: dict[str, str] = {}
    if report.is_file():
        for case in ElementTree.parse(report).getroot().iter("testcase"):
            name = case.get("name") or ""
            bad = [c for c in case if c.tag in ("failure", "error")]
            if bad:
                msg = (bad[0].get("message") or bad[0].text or "").strip().splitlines()
                failed[name] = msg[0][:200] if msg else "failed"
            elif name:
                passed.append(name)
    return {"process_exit": proc.returncode, "passed_ids": sorted(passed),
            "failed_ids": dict(sorted(failed.items())), "observed": report.is_file(),
            "output_tail": (proc.stdout or "").strip().splitlines()[-6:]}


TIMEOUT_S = 120


def run_probes(repo: Path, probes: list[dict], timeout_s: int = TIMEOUT_S) -> dict:
    """Run the derived probes against a throwaway copy; the delivered tree is only read."""
    tmp = Path(tempfile.mkdtemp(prefix="boundary-probe-"))
    try:
        copy = tmp / "repo"
        shutil.copytree(repo, copy,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".git"))
        target = copy / "tests" / "test_zz_boundary_probe.py"
        if target.exists():
            return {"ran": False, "why": f"the delivered tree already ships {target.name}"}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(probe_source(probes), encoding="utf-8")
        report = tmp / "probe.xml"
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:warnings",
             "-o", "addopts=", "--rootdir=.", f"--junitxml={report}",
             "tests/test_zz_boundary_probe.py"],
            cwd=copy, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout_s,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
                 "PYTHONSAFEPATH": "1"})
        observed = collect(report, proc)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ran": False, "why": f"{type(exc).__name__}: {exc}"}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"ran": True, **observed}


def probe(repo: Path, criteria: Path | str) -> dict:
    """The whole observation as one dict, for a decision record or a replay to quote.

    ``criteria`` is a path OR the request text itself, so ``bench/run_task.py`` can hand over
    the criteria it already holds in memory instead of writing a file just to read it back.
    """
    if isinstance(criteria, Path):
        text, label = criteria.read_text(encoding="utf-8"), str(criteria)
    else:
        text, label = criteria, "<in-memory criteria>"
    probes, notes = derive(text)
    result = {"repo": str(repo), "criteria": label, "derived": len(probes),
              "notes": notes, "probes": probes}
    if not probes:
        result.update(ran=False, green=False, why="no probe could be derived from the criteria")
        return result
    ran = run_probes(repo, probes)
    result.update(ran)
    result["green"] = bool(ran.get("ran") and ran.get("observed")
                           and not ran.get("failed_ids") and ran.get("process_exit") == 0)
    return result


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--criteria", required=True, type=Path, help="request text to derive probes from")
    ap.add_argument("--repo", required=True, type=Path, help="delivered tree to probe (read-only)")
    ap.add_argument("--print-probes", action="store_true", help="print the derived probe source")
    ap.add_argument("--json", type=Path, help="also write the full observation here")
    args = ap.parse_args(argv[1:])
    if not args.criteria.is_file():
        print(f"FAIL no criteria file: {args.criteria}")
        return 2
    if not args.repo.is_dir():
        print(f"FAIL no delivered tree: {args.repo}")
        return 2
    result = probe(args.repo, args.criteria)
    if args.print_probes:
        print(probe_source(result["probes"]))
    for note in result["notes"]:
        print(f"note  {note}")
    if args.json:
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
    if not result["ran"]:
        print(f"FAIL {result['why']}")
        return 2
    for pid, msg in result["failed_ids"].items():
        print(f"FAIL {pid}: {msg}")
    ok, bad = len(result["passed_ids"]), len(result["failed_ids"])
    print(f"boundary-probe {'green' if result['green'] else 'red'}: {ok} passed, {bad} failed, "
          f"{result['derived']} derived from {args.criteria.name} against {args.repo.name}")
    return 0 if result["green"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
