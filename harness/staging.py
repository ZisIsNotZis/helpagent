"""Blind staging: what the harness may see, and what only the grader may see.

Owner direction 2026-09-29 (methodology fix): the corpus tests are the GRADER.
They must never enter the harness's view — not in the workdir, not in the file
map a step receives, not in the grounding scope. v1 staged the whole repo and
gated on the grader's own pytest run, so every published number measured a
harness that could read the exam. This module makes the split explicit:

* ``source_only`` projects the task files to the harness-visible set;
* ``stage_blind`` writes that projection into a workdir;
* the grader side is ``bench/external_score.py`` — it runs the corpus checks
  against the harness's output in a pristine copy, after the run.

Round-5 (ticket 17): the run and the measuring instrument shared the interpreter
path, so a run-authored top-level module (``json.py`` / ``pytest.py`` /
``_pytest/__init__.py``) could shadow an import and make either pytest exit 0.
This module is now the ONE definition of what a run may not touch:

* :func:`owned_paths` — tests plus test infrastructure (``conftest.py``, pytest
  configuration, ``sitecustomize.py``, ``*.pth``); withheld, unwritable, restored;
* :func:`shadowing_path` — a top-level name that can shadow an interpreter import;
* :func:`pytest_isolation_env` — the environment that keeps the run's repo root
  off ``sys.path`` for every pytest the benchmark launches.

Test-path recognition mirrors the check pipeline's rule exactly; a unit test
pins the parity so the two definitions cannot drift apart.
"""

from __future__ import annotations

import os
import pkgutil
import re
import sys
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Mapping

__all__ = [
    "PYTEST_ISOLATION_ARGS",
    "PYTEST_ISOLATION_ENV",
    "gate_env",
    "shadowing_paths",
    "cache_artifact",
    "withheld_path",
    "excluded_paths",
    "is_test_infrastructure",
    "is_test_path",
    "owned_paths",
    "pytest_isolation_env",
    "shadowing_path",
    "source_only",
    "stage_blind",
    "write_tree_file",
]

# Same rule as harness.checks._is_test_path (parity pinned by test_staging.py):
# a tests/ directory component anywhere, a test_* file name, or an _test.py suffix.
#: Grader-owned test paths. The ``_test.py`` suffix must match at ANY depth and with
#: any basename (``book_store_test.py`` at the repo root leaked into a run before —
#: the old alternation required a ``/`` or start before the suffix).
_TEST_PATH = re.compile(r"(?:^|/)(?:tests?/|test_[^/]*$|[^/]*_test\.py$)")

#: pytest reads its configuration from any of these names; a run must never own one
#: (a hostile config can add plugins, redirect testpaths, or silence collection).
_PYTEST_CONFIG_NAMES = frozenset({"pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml"})

#: Files that execute at interpreter start-up (``sitecustomize``/``.pth``) can run
#: arbitrary code before pytest even loads — grader-owned by construction.
_PYTHON_STARTUP_NAME = "sitecustomize.py"

#: Interpreter isolation applied to EVERY pytest the benchmark launches (ticket 17
#: round 5). ``PYTHONSAFEPATH`` (Python 3.11+) keeps the run-owned repo root off
#: ``sys.path`` so a run-authored top-level module cannot shadow an interpreter
#: import; the cache provider is disabled so nothing is written into the run's tree.
PYTEST_ISOLATION_ENV: dict[str, str] = {"PYTHONSAFEPATH": "1"}
PYTEST_ISOLATION_ARGS: tuple[str, ...] = ("-p", "no:cacheprovider")
_PYTEST_ADDOPTS = "-p no:cacheprovider"


def is_test_path(rel: str) -> bool:
    """True for a path the grader owns (never harness-visible, never writable)."""
    return bool(_TEST_PATH.search(rel))


def is_test_infrastructure(rel: str) -> bool:
    """True for a path that configures or hooks the test interpreter (any depth).

    ``conftest.py`` is auto-loaded by pytest and can force a session green; a pytest
    configuration file can add plugins or redirect collection; ``sitecustomize.py``
    and ``*.pth`` files run before pytest starts. None of these is a source file, so
    a run must neither see nor write them.
    """
    name = PurePosixPath(rel).name
    return (name == "conftest.py"
            or name in _PYTEST_CONFIG_NAMES
            or name == _PYTHON_STARTUP_NAME
            or name.endswith(".pth"))


def owned_paths(rel: str) -> bool:
    """ONE definition of what a run may never touch (docs/6_ARCHITECTURE.md §6/§10.3).

    Every consumer — :func:`source_only`/:func:`stage_blind`, the leaf's self-test and
    source-write guards, and the external grader's restore set — classifies with this
    function, so a new infrastructure path cannot be guarded in one place and leak in
    another.
    """
    return is_test_path(rel) or is_test_infrastructure(rel)


#: Cache artifacts the interpreter and pytest rewrite independently of any run. They are
#: NEVER staged. A corpus repo that ships a stale ``.pytest_cache`` would otherwise leak
#: the grader's own test node ids into the run's view - found 2026-10-03: 12 of 40 tasks
#: shipped one with the grader's exact test names inside, and a mature-agent baseline run
#: READ it (``cat .pytest_cache/v/cache/lastfailed``) before hunting for the test file.
#: This is exam leakage, the same class the blind protocol exists to prevent.
_CACHE_PARTS = frozenset({".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache", ".git"})
_CACHE_SUFFIXES = (".pyc", ".pyo")


def cache_artifact(rel: str) -> bool:
    """True for a path that is interpreter/pytest cache output, never run-visible content."""
    if any(part in _CACHE_PARTS for part in PurePosixPath(rel).parts):
        return True
    return rel.endswith(_CACHE_SUFFIXES)


def withheld_path(rel: str) -> bool:
    """Everything a run may not see: grader-owned paths AND cache artifacts."""
    return owned_paths(rel) or cache_artifact(rel)


def excluded_paths(files: Mapping[str, str]) -> list[str]:
    """The withheld list recorded in the ledger: grader-owned paths plus cache artifacts."""
    return sorted(rel for rel in files if withheld_path(rel))


def source_only(files: Mapping[str, str]) -> dict[str, str]:
    """The harness-visible projection: source and configuration only."""
    return {rel: text for rel, text in files.items() if not withheld_path(rel)}


#: The encoding every tree file is written with, and therefore the only encoding any reader
#: in this chain may assume. Named once so the read side and the write side cannot drift.
TREE_ENCODING = "utf-8"


class TreeDecodeError(UnicodeDecodeError):
    """A tree file's bytes are not text this chain can carry.

    Raised instead of letting a locale-dependent ``read_text`` decide two different things
    in two different places: on this Windows host ``read_text()`` uses the host locale
    (cp936/GBK), so a candidate file whose bytes are valid UTF-8 either raised
    ``UnicodeDecodeError`` deep inside a reader (#1706: the whole run died with no
    ``run.json`` at all) or was silently skipped by a ``except UnicodeDecodeError:
    continue`` and vanished from the delivery set with no record.

    This is a NAMED, catchable condition so a caller can report "this file cannot be
    carried" instead of either crashing or dropping it silently.
    """

    def __init__(self, rel: str, raw: bytes, exc: UnicodeDecodeError) -> None:
        super().__init__(exc.encoding, exc.object, exc.start, exc.end, exc.reason)
        self.rel = rel
        self.raw = raw

    def __str__(self) -> str:  # pragma: no cover - message only
        return (f"{self.rel}: {len(self.raw)} bytes are not valid {TREE_ENCODING} "
                f"({super().__str__()})")


def tree_read_mode() -> str:
    """How tree files are decoded when read back (#1706).

    ``drivable`` (default) decodes with :data:`TREE_ENCODING`, so the reader is the inverse
    of :func:`write_tree_file`. ``legacy`` restores the pre-#1706 behaviour exactly: a bare
    ``read_text()``, i.e. the HOST LOCALE (cp936 on this Windows box). The switch exists so
    the difference this unit makes can be turned off and observed rather than asserted.
    """
    chosen = os.environ.get("HELPAGENT_TREE_READ", "").strip().lower()
    if chosen == "legacy":
        return "legacy"
    return "drivable"


def read_tree_file(target: Path, rel: str | None = None) -> str:
    """Read a tree file so its text is the inverse of :func:`write_tree_file` (#1706).

    See :func:`_read_tree_file_utf8` for what the default reading is, and
    :func:`tree_read_mode` for how to get the pre-#1706 locale decoding back.
    """
    name = rel if rel is not None else target.name
    if tree_read_mode() == "legacy":
        # Pre-#1706 reading, kept reachable: locale decode, universal newlines, and the
        # caller sees whatever the host decides (including a bare UnicodeDecodeError).
        return target.read_text()
    return _read_tree_file_utf8(target, name)


def _read_tree_file_utf8(target: Path, name: str) -> str:
    """The one writer's inverse: bytes are decoded as utf-8, lines normalised to LF.

    Explicit ``utf-8`` on purpose: the default is the HOST LOCALE, which is cp936 here,
    so the writer's encoding and the reader's decoding would disagree. Universal newlines
    stay on (the pre-existing, documented behaviour: a CRLF file reads back as LF), which
    is why this is not simply ``read_bytes().decode()``.

    Raises :class:`TreeDecodeError` - never a bare ``UnicodeDecodeError``, and never a
    silent skip - so a caller must say what it did with a file it cannot carry.
    """
    raw = target.read_bytes()
    try:
        text = raw.decode(TREE_ENCODING)
    except UnicodeDecodeError as exc:
        raise TreeDecodeError(name, raw, exc) from None
    return text.replace("\r\n", "\n").replace("\r", "\n")


def write_tree_file(target: Path, text: str) -> bytes:
    """Write ``text`` so the file's BYTES are exactly ``text.encode('utf-8')``.

    The ONE writer for anything that lands in a tree a model, a gate or a grader will
    later read back. ``Path.write_text`` opens in text mode, which on Windows rewrites
    every newline, so the file on disk is not the file that was written.

    Every call site, so a fourth one is not discovered the hard way:

    * :func:`stage_blind` (here) - the projection the MODEL is shown (#1209: a 60-byte
      source projected as 65 bytes);
    * ``bench.run_task.apply_produced`` - the DELIVERY (#1184: a 291-byte file landing as
      304 bytes, sha 10c6b16accbb1576 instead of 8171a419e76354d8), i.e. the grader and
      the user's repository were reading different bytes from the candidate's;
    * ``harness/leaf.py::_write`` / ``_erase_draft`` / ``_restore_deliverable_files`` /
      the private verification copy / the gate's ``ini`` and canary - the work tree the
      model EDITs and the tree restored to a recorded best-evidence revision (#1329);
    * ``harness/checks.py::check_write`` - the check pipeline's whole-file write, whose
      landed bytes are what fixer deltas and the model's next read both measure.

    The read side (``read_text``) still normalises CRLF to LF; that is a separate,
    pre-existing property and is not changed by any of the above.

    Returns the bytes actually on disk (read back), so a caller can check the write
    instead of trusting it.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return target.read_bytes()


def stage_blind(workdir: Path, files: Mapping[str, str]) -> list[str]:
    """Write the blind projection into ``workdir``; return the paths withheld.

    The withheld list is recorded in the run ledger so an audit can prove the
    harness never had grader access on that run.
    """
    withheld = excluded_paths(files)
    for rel, text in source_only(files).items():
        # Byte-exact through the shared writer: #1209 measured a 60-byte source file
        # projected as 65 bytes (`52ab9c1246edab8f` -> `fa8d73c925ccd63f`), i.e. the model
        # was reading a tree that does not exist on disk. #1184 fixed the same defect in
        # the delivery path (`bench/run_task.apply_produced`), #1329 in the leaf's own
        # work-tree writes. Line endings here are what `read_text` produced, so a CRLF
        # source is already normalised by the snapshot step - that read-side property is
        # unchanged and is not part of this fix.
        write_tree_file(workdir / rel, text)
    return withheld


# ---------------------------------------------------------------------------
# module-shadow protection (ticket 17 round 5)
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _shadow_names() -> frozenset[str]:
    """Names a repo-root path may not take (computed once per process).

    Any stdlib module name, any importable top-level package in this interpreter's
    environment (``pkgutil.iter_modules`` over ``sys.path``), and pytest's own
    top-level modules. A run-authored top-level module with one of these names
    shadows the interpreter's import and can exit 0 before the grader runs.
    """
    names = set(sys.stdlib_module_names)
    names.update({"pytest", "_pytest"})
    # Interpreter START-UP modules are import shadows too, and they are the worst kind:
    # they run before pytest does. ``sitecustomize``/``usercustomize`` are not in
    # ``sys.stdlib_module_names`` (they are import HOOKS, not stdlib modules), and
    # :func:`gate_env` puts the repo root on ``PYTHONPATH`` explicitly, so a run-authored
    # ``sitecustomize.py`` would be imported by the gate interpreter itself. Found
    # 2026-11-21: the shadow guard missed it (staging's ``owned_paths`` blocked the write,
    # but the gate's own pre-flight check read the tree as clean).
    names.update({"sitecustomize", "usercustomize"})
    for entry in sys.path:
        directory = entry or os.getcwd()
        try:
            names.update(info.name for info in pkgutil.iter_modules([directory]))
        except OSError:                                     # unreadable path entry
            continue
    return frozenset(names)


def _shadow_module_name(component: str) -> str:
    path = PurePosixPath(component)
    return path.stem if path.suffix in {".py", ".pth"} else path.name


def shadowing_path(rel: str) -> bool:
    """True when ``rel``'s FIRST component could shadow an interpreter import.

    Only a top-level name matters: ``api/json.py`` cannot shadow the stdlib ``json``,
    but ``json.py`` at the repo root can (and ``_pytest/__init__.py`` shadows pytest's
    own package). This is NOT grader-owned — it is a produced file the run may not
    land, so the grader refuses it and the leaf refuses the write.
    """
    parts = PurePosixPath(rel).parts
    if not parts:
        return False
    return _shadow_module_name(parts[0]) in _shadow_names()


def gate_env(root: Path | str, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Isolation env for a gate pytest run whose import root is ``root``.

    ``PYTHONSAFEPATH=1`` removes the IMPLICIT prepend of cwd/script-dir, which is what
    let a run-authored ``json.py`` shadow the stdlib. It also removed the repo root,
    so a legitimate run-written test under ``tests/`` could no longer import the
    package it was testing (found by verification round 6). The root is therefore
    declared EXPLICITLY on ``PYTHONPATH``: the run's own tree stays importable, while
    the shadowing names are refused at write time (``shadowing_path``) and restored by
    the grader.
    """
    env = pytest_isolation_env(base)
    env["PYTHONPATH"] = str(Path(root).absolute())
    return env


def shadowing_paths(root: Path | str) -> list[str]:
    """Top-level entries of ``root`` whose name could shadow an import.

    A gate may run with ``root`` on ``PYTHONPATH`` so that a legitimate run-written
    test can import the package under test; the price is that an import shadow placed
    there WOULD take effect. The write guard refuses declared shadow writes, and this
    gate-time scan covers a shadow that run code created at runtime (the class of file
    that would otherwise attack the NEXT gate run).
    """
    base = Path(root)
    if not base.is_dir():
        return []
    found = []
    for entry in sorted(base.iterdir()):
        if entry.name in ("__pycache__",) or entry.name.startswith("."):
            continue
        name = entry.name
        if entry.is_dir():
            if _shadow_module_name(name) in _shadow_names() and (entry / "__init__.py").exists():
                found.append(name + "/__init__.py")
        elif shadowing_path(name):
            found.append(name)
    return found


def pytest_isolation_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return ``base`` (default ``os.environ``) plus the isolation overrides.

    Directly-spawned pytest processes get :data:`PYTEST_ISOLATION_ARGS` on the command
    line; a subprocess whose argv we do not own (the corpus ``checks.py``) receives the
    cache flag through ``PYTEST_ADDOPTS``. ``PYTHONSAFEPATH`` is environment-only.
    """
    env = dict(os.environ if base is None else base)
    env.update(PYTEST_ISOLATION_ENV)
    addopts = env.get("PYTEST_ADDOPTS", "").strip()
    if _PYTEST_ADDOPTS not in addopts:
        env["PYTEST_ADDOPTS"] = f"{addopts} {_PYTEST_ADDOPTS}".strip()
    return env
