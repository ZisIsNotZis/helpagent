"""Shared call shapes for the CLI's external judge and trusted local replay."""
from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path

from bench.delivery_record import manifest_sha256, tree_digest_of
from harness.staging import cache_artifact

DRIVER = "helpagent-python-external-v1"
SHAPE_MODES = {"declared-only": ("declared",), "both": ("declared", "neutral")}
SHAPE_SOURCES = {"declared-only": "HELPAGENT_ORACLE_SHAPES=declared",
                 "both": "default (both shapes; set HELPAGENT_ORACLE_SHAPES=declared for the #1209 read)"}

# The oracle has __file__ for its own data, but the caller's __main__ and argv[0]
# do not name it. Keep this exact source shared rather than executing recorded -c text.
_NEUTRAL_DRIVER = (
    "import sys\n"
    "target, tree = sys.argv[1], sys.argv[2]\n"
    "source = open(target, 'rb').read()\n"
    "sys.argv = ['-c', tree]\n"
    "globs = {'__name__': '__main__', '__file__': target, '__builtins__': __builtins__}\n"
    "exec(compile(source, target, 'exec'), globs)\n"
)


@cache
def python_receipt() -> dict:
    """Record the actual executable, with a portable identity for compatible replay."""
    with Path(sys.executable).open("rb") as fh:
        sha = hashlib.file_digest(fh, "sha256").hexdigest()
    return {"executable": sys.executable, "sha256": sha, "platform": sys.platform,
            "implementation": sys.implementation.name, "version": platform.python_version()}


def _oracle_invocation(script: Path, tree: Path, shape: str) -> list[str]:
    if shape == "neutral":
        return [sys.executable, "-c", _NEUTRAL_DRIVER, str(script), str(tree)]
    if shape == "declared":
        return [sys.executable, str(script), str(tree)]
    raise ValueError(f"unsupported external shape: {shape}")


def summarize(readings: list[dict]) -> dict:
    if not readings or not all(r.get("ran") for r in readings):
        return {"ran": False, "green": None, "greens": {},
                "shapes_disagree": False, "deciding_shape": None}
    greens = {r["shape"]: r["green"] for r in readings}
    return {"ran": True, "green": all(greens.values()), "greens": greens,
            "shapes_disagree": len(set(greens.values())) > 1,
            "deciding_shape": next((shape for shape, ok in greens.items() if not ok), None)}


def run_shape(script: Path, tree: Path, timeout: int, shape: str, scratch: Path,
              *, expected_manifest: str | None = None) -> dict:
    """Copy and read one assignment; replay checks its copied manifest before execution."""
    assigned = scratch / ("app_" + os.urandom(4).hex()) / "tree"
    cwd = scratch / ("run_" + os.urandom(4).hex())
    argv = _oracle_invocation(script, assigned, shape)
    reading = {"shape": shape, "argv": argv, "cwd": str(cwd), "tree_arg": str(assigned)}

    def ignore_cached(directory, names):
        return [name for name in names if cache_artifact(
            (Path(directory) / name).relative_to(tree).as_posix())]

    try:
        shutil.copytree(tree, assigned, ignore=ignore_cached)
        manifest = tree_digest_of(assigned)
        digest = manifest_sha256(manifest)
        reading["assignment_sha256"] = digest
        if expected_manifest is not None and digest != expected_manifest:
            raise ValueError("the copied assignment does not match the recorded bytes")
        cwd.mkdir()
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("PYTEST", "GIT_")) and k not in {"LC_ALL", "PYTHONPATH"}}
        done = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=timeout,
                              env=env, stdin=subprocess.DEVNULL, shell=False)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {**reading, "ran": False, "green": None, "why": f"{type(exc).__name__}: {exc}"}
    # Keep the two streams framed separately. No decoding, newline conversion, or
    # replacement before hashing. Only the diagnostic tail is decoded.
    streams = {key: {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
               for key, raw in (("stdout", done.stdout), ("stderr", done.stderr))}
    tail = (done.stdout + done.stderr).decode("utf-8", "replace").strip().splitlines()[-6:]
    return {**reading, "ran": True, "green": done.returncode == 0, "exit": done.returncode,
            "streams": streams, "stdout_tail": tail}
