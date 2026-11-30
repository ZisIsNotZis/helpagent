"""Render a non-applicable comparison from two stable, on-disk output trees."""
from __future__ import annotations

import json
from pathlib import Path

from bench.delivery_record import CANDIDATE_TREES, REVIEW_TREE, byte_evidence, manifest_sha256
from harness.staging import cache_artifact

COMPARISON_NAME = "review-vs-terminal.txt"
_MAX_ENTRIES = 4096
_MAX_TREE_BYTES = 2 * 1024 * 1024


def _read_tree(root: Path) -> dict[str, bytes]:
    if root.resolve(strict=True) != root.absolute() or not root.is_dir():
        raise ValueError("comparison tree is not a real directory at its recorded location")
    remaining = _MAX_TREE_BYTES
    files = {}
    for count, path in enumerate(root.rglob("*"), 1):
        if count > _MAX_ENTRIES:
            raise ValueError("comparison tree exceeds entry limit")
        if path.is_symlink() or path.is_junction():
            raise ValueError("comparison tree contains a link or junction")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError("comparison tree contains a non-regular file")
        rel = path.relative_to(root).as_posix()
        if cache_artifact(rel):
            continue
        with path.open("rb") as src:
            raw = src.read(remaining + 1)
        remaining -= len(raw)
        if remaining < 0:
            raise ValueError("comparison tree exceeds byte limit")
        files[rel] = raw
    return files


def _content(lines: list[str], side: str, raw: bytes) -> None:
    lines.append(f"  {side} ({len(raw)} bytes; SHA-256 {byte_evidence(raw)['sha256']}):")
    if not raw:
        lines.append('    "" (empty file)')
        return
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        lines.append("    Hex (not UTF-8):")
        lines.extend(f"    {raw[i:i + 32].hex()}" for i in range(0, len(raw), 32))
    else:
        # Escaping each source line keeps CRLF, EOF, and control bytes visible without
        # producing patch syntax or letting a file line look like a report heading.
        pieces = text.split("\n")
        lines.extend("    " + json.dumps(line + "\n") for line in pieces[:-1])
        if pieces[-1]:
            lines.append("    " + json.dumps(pieces[-1]))


def render_review_comparison(base: Path) -> tuple[bytes, dict]:
    """Read output files only. Return the report bytes and their source identities."""
    terminal_tree = CANDIDATE_TREES["terminal"]
    review = _read_tree(base / REVIEW_TREE)
    terminal = _read_tree(base / terminal_tree)
    added = review.keys() - terminal.keys()
    removed = terminal.keys() - review.keys()
    common = review.keys() & terminal.keys()
    changed = {p for p in common if review[p] != terminal[p]}
    lines = [
        "REVIEW vs TERMINAL — comparison report, not a patch",
        f"Review:   {REVIEW_TREE} (earlier candidate; review only, not certified or applied)",
        # "the final delivery tree" read as "the good side". What this line may say is what
        # HAPPENED to the tree (it is what the run delivered), never how it was judged.
        f"Terminal: {terminal_tree} (what this run delivered - delivered is not accepted)",
        "diff.patch is separate: it describes the terminal changes against the original snapshot.",
        "Direction: terminal -> review. File bytes only; product caches are excluded.",
        # Neither side is endorsed, and the direction is not a ranking: "Terminal" is what
        # was delivered, not what was accepted. The run-level judgement lives in the
        # artifacts named below and is deliberately NOT imported here (#3049 keeps this
        # report reading only the two trees, so editing run.json cannot silently rewrite
        # it). Naming them without reading them keeps the report independent while giving a
        # reader a route to the run-level judgement; whether that route is followed is a
        # readability question, not something this wording can guarantee.
        "Neither side is endorsed: 'Terminal' is what was delivered, not what was accepted;",
        "'Review' is not certified and was not applied. Direction is not a ranking.",
        "Whether either satisfies the request is not answerable here. Next to diff.patch:",
        "run.json's gate_reading is the frozen gate's verdict, and trajectory.jsonl's",
        "criterion_ledger carries the per-requirement states. Those two can disagree about the",
        "same delivered bytes; this file only compares file bytes.",
        "",
        f"Files: {len(common) - len(changed)} identical, {len(changed)} changed, "
        f"{len(added)} added in review, {len(removed)} removed in review.",
    ]
    if not (added or removed or changed):
        lines.append("No differences: all compared file bytes are identical.")
    else:
        lines.append("Below are the complete differing file contents by side; quoted lines show line endings.")
    for path in sorted(added | removed | changed):
        status = ("ADDED (only in review)" if path in added else
                  "REMOVED (only in terminal)" if path in removed else "CHANGED")
        lines.extend(("", f"{status}: {json.dumps(path)}"))
        if path in terminal:
            _content(lines, "Terminal", terminal[path])
        if path in review:
            _content(lines, "Review", review[path])
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    return raw, {
        "path": COMPARISON_NAME,
        "terminal_tree": terminal_tree,
        "terminal_tree_sha256": manifest_sha256({p: byte_evidence(b) for p, b in terminal.items()}),
        "review_tree_sha256": manifest_sha256({p: byte_evidence(b) for p, b in review.items()}),
        "bytes": byte_evidence(raw),
    }
