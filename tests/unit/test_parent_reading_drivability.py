"""#1355b: a test file whose functions take a pytest fixture must not be JUDGED.

Taken verbatim from T-31's `repo/tests/test_chain.py` shape: `monkeypatch` as a parameter,
and **no** `import pytest` anywhere. `_undrivable_reason` therefore does NOT catch it (its
import scan finds nothing), its fixture-argument scan DOES - and before this unit the
caller-held reading drove every file anyway, so each fixture test came back as
`TypeError: missing 1 required positional argument: 'monkeypatch'` on a correct fix and the
verdict turned that into NOT SUCCESS.
"""
from __future__ import annotations

from pathlib import Path

from bench.run_task import (
    _parent_line,
    _run_parent_reading,
    _undrivable_reason,
    _verdict,
)

GOOD = '''"""Timeout threaded through."""


def send(url, payload, timeout=1.0):
    return f"200:{url}:{payload}"
'''

# T-31 shape: a fixture parameter, and pytest is NOT imported.
TEST_FIXTURE_NO_IMPORT = '''from api.transport import send


def test_transport_accepts_timeout():
    assert send("/u", "p", timeout=2.5) == "200:/u:p"


def test_client_threads_timeout(monkeypatch):
    seen = {}

    def fake_send(url, payload, timeout=1.0):
        seen["timeout"] = timeout
        return "ok"

    monkeypatch.setattr("api.transport.send", fake_send)
    assert seen == {}
'''

TEST_PLAIN = '''from api.transport import send


def test_transport_accepts_timeout():
    assert send("/u", "p", timeout=2.5) == "200:/u:p"
'''


def _repo(tmp_path: Path, test: str) -> Path:
    repo = tmp_path / "repo"
    (repo / "api").mkdir(parents=True)
    (repo / "api" / "__init__.py").write_text("")
    (repo / "api" / "transport.py").write_text(GOOD)
    (repo / "tests").mkdir()
    (repo / "tests" / "__init__.py").write_text("")
    (repo / "tests" / "test_chain.py").write_text(test)
    return repo


def test_the_fixture_file_is_detectable_before_it_is_driven(tmp_path: Path) -> None:
    """It does not import pytest, so only the argument scan can catch it."""
    repo = _repo(tmp_path, TEST_FIXTURE_NO_IMPORT)
    reason = _undrivable_reason(repo, "tests/test_chain.py")
    assert reason is not None, "the argument scan must catch a fixture parameter"
    # #1511: the message names the parameters an ORDINARY CALLER must supply. The old wording
    # ("takes fixture arguments") is what made `unittest.TestCase`'s `self` look undrivable.
    assert "needs parameters an ordinary caller cannot supply" in reason
    assert "monkeypatch" in reason
    assert "imports pytest" not in reason


def test_a_fixture_file_is_skipped_not_judged(tmp_path: Path) -> None:
    repo = _repo(tmp_path, TEST_FIXTURE_NO_IMPORT)
    reading = _run_parent_reading(repo, timeout=120)
    # Nothing drivable is left, so the reading says so instead of inventing a red.
    assert reading["status"] == "unavailable", reading
    assert reading["ran"] is False
    assert "needs parameters an ordinary caller cannot supply" in reading["why"]
    verdict = _verdict(True, {}, {}, {"intact": True}, {}, parent=reading)
    assert verdict.startswith("SUCCESS"), verdict


def test_a_drivable_file_next_to_an_undrivable_one_still_decides(tmp_path: Path) -> None:
    """Per-file skip, not all-or-nothing: one skippable file must not blind the reading."""
    repo = _repo(tmp_path, TEST_PLAIN)
    (repo / "tests" / "test_fixture.py").write_text(TEST_FIXTURE_NO_IMPORT)
    reading = _run_parent_reading(repo, timeout=120)
    assert reading["ran"] is True
    assert reading["statuses"] == {"tests/test_chain.py": "green"}, reading
    assert set(reading["skipped"]) == {"tests/test_fixture.py"}
    assert "status=green" in _parent_line(reading)


def test_an_import_pytest_file_is_still_driven(tmp_path: Path) -> None:
    """#1355b: the guard keys on CALLABILITY, not on `import pytest`.

    A test file that imports pytest but whose functions take no arguments IS drivable, and
    skipping it would be a false green: `probe-pytest-import.json` shows the caller-held
    reading catching a pytest-only CHEAT red through exactly such a file. Only a function
    that cannot be called with no arguments is undrivable.
    """
    repo = _repo(tmp_path, TEST_PLAIN.replace(
        'from api.transport import send',
        'import pytest\n\nfrom api.transport import send'))
    assert _undrivable_reason(repo, "tests/test_chain.py", pytest_import="allows") is None
    # the neutral reading's stricter default still refuses it (unchanged behaviour)
    assert _undrivable_reason(repo, "tests/test_chain.py") == \
        "tests/test_chain.py imports pytest"
    reading = _run_parent_reading(repo, timeout=120)
    assert reading["status"] == "green", reading
    assert reading["skipped"] == {}


def test_an_honest_delivery_is_still_green(tmp_path: Path) -> None:
    repo = _repo(tmp_path, TEST_PLAIN)
    reading = _run_parent_reading(repo, timeout=120)
    assert reading["status"] == "green"
    verdict = _verdict(True, {}, {}, {"intact": True}, {}, parent=reading)
    assert verdict.startswith("SUCCESS")
    assert "parent-held expectation" in verdict
