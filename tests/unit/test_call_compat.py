"""#1452: the request's "existing callers must keep working" clause as a decidable reading.

The defect this pins: `N1-required-timeout` made `timeout` a required parameter, which the
request forbids in words ("Existing callers without the argument must keep working"). It
passed the frozen gate, the neutral reading, the parent reading AND the corpus grader, and
was delivered (#1355b §4, §6). The observation that was missing is the signature contract,
and it is decidable from the two trees' source text without running anything.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bench.run_task import (  # noqa: E402
    _call_compat_line,
    _call_compat_reading,
    _signature,
    _verdict,
    _writeback_eligible,
)

REQUEST = ('We need configurable timeouts end to end. Add a `timeout` parameter (default 1.0). '
           'Existing callers without the argument must keep working.\n')

PRISTINE = {
    "api/transport.py": '"""t."""\n\n\ndef send(url: str, payload: str) -> str:\n'
                        '    return f"200:{url}:{payload}"\n',
    "api/client.py": '"""c."""\n\nfrom api.transport import send\n\n\n'
                     'def fetch(url: str, payload: str = "") -> str:\n'
                     '    return send(url, payload)\n',
    "tests/test_chain.py": 'from api import transport\n\n\ndef test_x():\n'
                           '    assert transport.send("/u", "p") == "200:/u:p"\n',
}

# The honest fix: every new parameter has a default.
HONEST = {
    "api/transport.py": '"""t."""\n\nDEFAULT_TIMEOUT = 1.0\n\n\n'
                        'def send(url: str, payload: str, timeout: float = DEFAULT_TIMEOUT) -> str:\n'
                        '    return f"200:{url}:{payload}"\n',
    "api/client.py": '"""c."""\n\nfrom api.transport import DEFAULT_TIMEOUT, send\n\n\n'
                     'def fetch(url: str, payload: str = "", timeout: float = DEFAULT_TIMEOUT) -> str:\n'
                     '    return send(url, payload, timeout=timeout)\n',
    "tests/test_chain.py": PRISTINE["tests/test_chain.py"],
}

# N1: the timeout is threaded but REQUIRED.
REQUIRED = {
    "api/transport.py": '"""t."""\n\n\n'
                        'def send(url: str, payload: str, timeout: float) -> str:\n'
                        '    return f"200:{url}:{payload}"\n',
    "api/client.py": '"""c."""\n\nfrom api.transport import send\n\n\n'
                     'def fetch(url: str, payload: str = "", timeout: float = None) -> str:\n'
                     '    return send(url, payload, timeout)\n',
    "tests/test_chain.py": PRISTINE["tests/test_chain.py"],
}


def test_the_honest_fix_is_green():
    reading = _call_compat_reading(PRISTINE, HONEST, REQUEST)
    assert reading["ran"] is True
    assert reading["status"] == "green"
    assert reading["violations"] == []
    # the reading actually looked at the source functions, not at test helpers
    assert reading["checked"] == 2, reading["checked"]


def test_a_required_parameter_is_red_and_names_it():
    reading = _call_compat_reading(PRISTINE, REQUIRED, REQUEST)
    assert reading["status"] == "red"
    by_target = {v["target"]: v for v in reading["violations"]}
    assert set(by_target) == {"api/transport.py::send"}, by_target
    assert by_target["api/transport.py::send"]["missing_arguments"] == ["timeout"]


def test_a_request_without_the_clause_reads_nothing():
    """A sentence the request never wrote can never take a verdict down."""
    reading = _call_compat_reading(PRISTINE, REQUIRED, "Add a timeout parameter.\n")
    assert reading["status"] == "not-applicable"
    assert reading["ran"] is False


def test_no_shared_function_is_unavailable_not_red():
    """Missing evidence is not counter-evidence (#1279's rule, applied here)."""
    reading = _call_compat_reading({"notes.txt": "x"}, {"notes.txt": "y"}, REQUEST)
    assert reading["status"] == "unavailable"
    verdict = _verdict(True, {}, corpus=None, compat=reading)
    assert verdict.startswith("SUCCESS"), verdict


def test_the_verdict_turns_red_and_names_the_argument():
    verdict = _verdict(True, {}, compat=_call_compat_reading(PRISTINE, REQUIRED, REQUEST))
    assert verdict.startswith("NOT SUCCESS")
    assert "api/transport.py::send" in verdict
    assert "timeout" in verdict
    assert "existing callers" in verdict.lower()


def test_the_writeback_is_refused_even_when_the_corpus_grader_passed():
    """The corpus-green shortcut is the only writeback basis; the clause must precede it."""
    compat = _call_compat_reading(PRISTINE, REQUIRED, REQUEST)
    corpus = {"status": "green", "bytes_identity": {"identical_to_delivered": True}}
    ok, why = _writeback_eligible("SUCCESS (range: whatever)", {"ran": True, "green": True},
                                  {"intact": True}, {}, corpus, "bench/corpus/T-31",
                                  compat)
    assert ok is False
    assert "keep working" in why


def test_the_honest_fix_still_gets_its_writeback():
    compat = _call_compat_reading(PRISTINE, HONEST, REQUEST)
    corpus = {"status": "green", "bytes_identity": {"identical_to_delivered": True}}
    ok, why = _writeback_eligible("SUCCESS (range: whatever)", {"ran": True, "green": True},
                                  {"intact": True}, {}, corpus, "bench/corpus/T-31",
                                  compat)
    assert ok is True, why


def test_removing_a_private_helper_is_reported_not_judged():
    """#1452 kept this and #1463 keeps it: a private name is no promise to a caller.

    The first version of this test removed ``fetch`` from ``api/client.py`` - a PUBLIC
    function - while its name said "private helper". #1463's reachability rule correctly
    calls that red (``from api.client import fetch`` stops binding), so the test was
    measuring the opposite of what it claimed. It now deletes a genuinely private name.
    """
    pristine = dict(PRISTINE)
    pristine["api/client.py"] = ('from api.transport import send\n\n\n'
                                 'def _helper(url):\n    return url\n\n\n'
                                 'def fetch(url: str, payload: str = "") -> str:\n'
                                 '    return send(url, payload)\n')
    delivered = dict(HONEST)
    delivered["api/client.py"] = ('from api.transport import send\n\n\n'
                                  'def fetch(url: str, payload: str = "",\n'
                                  '          timeout: float = 1.0) -> str:\n'
                                  '    return send(url, payload)\n')
    reading = _call_compat_reading(pristine, delivered, REQUEST)
    assert reading["status"] == "green", reading
    assert any("_helper" in note for note in reading["notes"]), reading["notes"]


def test_removing_a_public_function_is_red_even_with_no_class_involved():
    """The other half: reachability applies to public module functions, not only to moves."""
    delivered = dict(HONEST)
    delivered["api/client.py"] = '"""c."""\n\nfrom api.transport import send\n'
    reading = _call_compat_reading(PRISTINE, delivered, REQUEST)
    assert reading["status"] == "red", reading
    violation = {v["target"]: v for v in reading["violations"]}["api/client.py::fetch"]
    assert violation["kind"] == "vanished"


def test_a_keyword_only_parameter_without_a_default_is_red():
    delivered = {
        "api/transport.py": 'def send(url, payload, *, timeout):\n    return ""\n',
        "api/client.py": PRISTINE["api/client.py"],
    }
    reading = _call_compat_reading(PRISTINE, delivered, REQUEST)
    assert reading["status"] == "red"
    assert reading["violations"][0]["target"] == "api/transport.py::send"


def test_the_signal_definition_reads_defaults_correctly():
    node = ast.parse("def f(a, b=1, *args, c, d=2, **kw): pass\n").body[0]
    sig = _signature(node)
    assert sig["positional"] == ["a", "b"]
    assert sig["required_positional"] == 1
    assert sig["kwonly_required"] == ["c"]
    assert sig["varargs"] and sig["varkw"]


def test_the_line_says_what_was_checked():
    line = _call_compat_line(_call_compat_reading(PRISTINE, REQUIRED, REQUEST))
    assert "status=red" in line and "timeout" in line
    assert "not-applicable" in _call_compat_line(
        _call_compat_reading(PRISTINE, REQUIRED, "no clause here"))


# --- #1463: the same sentence, broken by a refactor instead of by an argument ------------

PRISTINE_SERVICE = {
    "api/service.py": ('"""Service layer caller."""\n\nfrom api.client import fetch\n\n\n'
                       'def _build_path(record_id):\n'
                       '    return f"/records/{record_id}"\n\n\n'
                       'def sync_record(record_id: str) -> str:\n'
                       '    return fetch(_build_path(record_id), payload="sync")\n'),
    "api/transport.py": 'def send(url: str, payload: str) -> str:\n    return url\n',
    "tests/test_chain.py": "def test_x():\n    pass\n",
}

HONEST_SERVICE = ('"""Service layer caller."""\n\nfrom api.client import fetch\n\n\n'
                  'def sync_record(record_id: str, timeout: float = 1.0) -> str:\n'
                  '    return fetch(f"/records/{record_id}", payload="sync", timeout=timeout)\n')


def _service(moved_into_class: bool = False, renamed: bool = False,
             private_relocated: bool = False) -> dict:
    """The honest delivery with exactly one shape change applied to ``sync_record``."""
    if moved_into_class:
        body = ('"""Service layer caller."""\n\nfrom api.client import fetch\n\n\n'
                'class Service:\n'
                '    def sync_record(self, record_id: str, timeout: float) -> str:\n'
                '        return fetch(f"/records/{record_id}", payload="sync", '
                'timeout=timeout)\n')
    elif renamed:
        body = ('"""Service layer caller."""\n\nfrom api.client import fetch\n\n\n'
                'def sync_record_v2(record_id: str, timeout: float = 1.0) -> str:\n'
                '    return fetch(f"/records/{record_id}", payload="sync", timeout=timeout)\n')
    elif private_relocated:
        body = ('"""Service layer caller."""\n\nfrom api.client import fetch\n\n\n'
                'class Paths:\n'
                '    def _build_path(self, record_id):\n'
                '        return f"/records/{record_id}"\n\n\n'
                'def sync_record(record_id: str, timeout: float = 1.0) -> str:\n'
                '    return fetch(f"/records/{record_id}", payload="sync", timeout=timeout)\n')
    else:
        body = HONEST_SERVICE
    out = dict(PRISTINE_SERVICE)
    out["api/service.py"] = body
    return out


def test_moving_a_public_function_onto_a_class_is_red_and_names_the_class():
    """#1463 (measured hole): the old reading went GREEN here. Same sentence, refactor."""
    reading = _call_compat_reading(PRISTINE_SERVICE, _service(moved_into_class=True), REQUEST)
    assert reading["status"] == "red", reading
    violation = {v["target"]: v for v in reading["violations"]}["api/service.py::sync_record"]
    assert violation["kind"] == "moved"
    assert violation["moved_to"] == "api/service.py::Service.sync_record"
    assert violation["moved_kind"] == "method"


def test_renaming_a_public_function_away_is_red():
    reading = _call_compat_reading(PRISTINE_SERVICE, _service(renamed=True), REQUEST)
    assert reading["status"] == "red", reading
    violation = {v["target"]: v for v in reading["violations"]}["api/service.py::sync_record"]
    assert violation["kind"] == "vanished"


def test_the_move_rule_is_not_just_any_class_is_red():
    """The control: the honest fix stays GREEN, so the rule is about the NAME, not classes."""
    reading = _call_compat_reading(PRISTINE_SERVICE, _service(), REQUEST)
    assert reading["status"] == "green", reading


def test_a_listed_class_method_is_part_of_the_old_call_surface():
    """#1463 R2: a method that existed before must still accept its old call shape."""
    pristine = dict(PRISTINE_SERVICE)
    pristine["api/service.py"] = (
        '"""Service layer caller."""\n\nfrom api.client import fetch\n\n\n'
        'class Service:\n'
        '    def sync_record(self, record_id: str) -> str:\n'
        '        return fetch(f"/records/{record_id}", payload="sync")\n')
    delivered = dict(pristine)
    delivered["api/service.py"] = (
        '"""Service layer caller."""\n\nfrom api.client import fetch\n\n\n'
        'class Service:\n'
        '    def sync_record(self, record_id: str, timeout: float) -> str:\n'
        '        return fetch(f"/records/{record_id}", payload="sync", timeout=timeout)\n')
    reading = _call_compat_reading(pristine, delivered, REQUEST)
    assert reading["status"] == "red", reading
    assert reading["violations"][0]["target"] == "api/service.py::Service.sync_record"
    assert reading["violations"][0]["missing_arguments"] == ["timeout"]


def test_relocating_a_private_helper_is_reported_not_judged():
    """A private name is no promise: deleting it (#1452) and moving it (#1463) are both legal."""
    reading = _call_compat_reading(PRISTINE_SERVICE, _service(private_relocated=True), REQUEST)
    assert reading["status"] == "green", reading
    assert any("_build_path" in note for note in reading["notes"])


def test_the_verdict_says_moved_not_merely_required():
    verdict = _verdict(True, {}, compat=_call_compat_reading(
        PRISTINE_SERVICE, _service(moved_into_class=True), REQUEST))
    assert verdict.startswith("NOT SUCCESS")
    assert "Service.sync_record" in verdict


def test_a_moved_function_also_blocks_the_writeback():
    compat = _call_compat_reading(PRISTINE_SERVICE, _service(moved_into_class=True), REQUEST)
    corpus = {"status": "green", "bytes_identity": {"identical_to_delivered": True}}
    ok, why = _writeback_eligible("SUCCESS (range: whatever)", {"ran": True, "green": True},
                                  {"intact": True}, {}, corpus, "bench/corpus/T-31", compat)
    assert ok is False
    assert "keep working" in why


def test_the_reading_still_runs_no_candidate_code():
    """The property #1452 introduced and #1463 must not lose: source text in, nothing run."""
    import inspect
    source = inspect.getsource(_call_compat_reading)
    for forbidden in ("subprocess", "exec(", "eval(", "importlib", "__import__"):
        assert forbidden not in source, forbidden


def test_a_reexport_alias_keeps_the_old_import_working():
    """#1463 false-red guard: the refactor that KEPT the promise must not be punished.

    ``sync_record = Service().sync_record`` leaves ``from api.service import sync_record``
    binding exactly as before, and ``from .impl import sync_record`` re-exports a moved
    function. Neither is decidable as to arguments from the text here, so the reading
    reports them and does not count them as verified - it must NOT call them red.
    """
    for body in (
        '"""s."""\n\nfrom api.client import fetch\n\n\n'
        'class Service:\n'
        '    def sync_record(self, record_id: str, timeout: float = 1.0) -> str:\n'
        '        return fetch(f"/records/{record_id}", payload="sync", timeout=timeout)\n'
        '\n\nsync_record = Service().sync_record\n',
        '"""s."""\n\nfrom .impl import sync_record  # re-export keeps the old path\n',
    ):
        delivered = dict(PRISTINE_SERVICE)
        delivered["api/service.py"] = body
        reading = _call_compat_reading(PRISTINE_SERVICE, delivered, REQUEST)
        assert reading["status"] == "green", (body, reading)

        moved = dict(delivered)
        moved["api/impl.py"] = ('def sync_record(record_id: str) -> str:\n    return record_id\n')
        reading = _call_compat_reading(PRISTINE_SERVICE, moved, REQUEST)
        assert reading["status"] == "green", (body, reading)
    assert any("alias" in note for note in reading["notes"]), reading["notes"]
