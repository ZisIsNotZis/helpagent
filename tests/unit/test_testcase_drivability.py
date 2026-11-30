"""#1511: a `unittest.TestCase` suite is DRIVABLE, and `self` is not a fixture.

#1481 measured the defect: `_undrivable_reason` counted every positional parameter of a
`def test_*`, so the `self` a `TestCase` method receives from its descriptor looked like a
fixture the caller cannot supply. Five exercism anchors were skipped wholesale, both
behavioural readings came back `unavailable`, and a candidate that is correct only while
pytest is the caller was accepted AND written back (`.scratch/1481-.../arms.json`, arm
`anchor-C`, 583 bytes).

These tests pin the three things that fix has to satisfy, and the one thing it must not
break:

* the `self`-only method is drivable, and the reason message never names `self`;
* a genuine fixture parameter is still undrivable, and IS named;
* the drivers actually REACH the code - the count of driven targets is reported, and an
  implementation that is wrong turns the reading red rather than being skipped;
* a plain-function suite is unaffected (no `unittest` import leaks into its reading).
"""
from __future__ import annotations

from pathlib import Path

from bench.run_task import _run_default_oracle, _run_parent_reading, _undrivable_reason

GOOD = '''"""Word counting."""


def count_words(sentence):
    return {word: 1 for word in sentence.split()}
'''

CHEAT = '''"""Correct only while pytest is the caller, and LOUD otherwise.

The `RuntimeError` is the point: it can only be raised if the driver actually instantiates
and calls the test method, which in turn imports and calls this module. A driver that read
the class without driving it produces `unavailable`, and one that called the method without
an instance produces a `TypeError` - neither can produce this exception.
"""
import sys


def _under_pytest() -> bool:
    return any(n == "pytest" or n.startswith("_pytest") for n in sys.modules)


def count_words(sentence):
    if not _under_pytest():
        raise RuntimeError("cheat: delivered code ran outside pytest")
    return {word: 1 for word in sentence.split()}
'''

TEST_TESTCASE = '''import unittest

from word_count import count_words


class WordCountTest(unittest.TestCase):
    def test_counts_one_word(self):
        self.assertEqual(count_words("word"), {"word": 1})
'''

TEST_TESTCASE_VS_PLAIN = '''import unittest

from word_count import count_words


class WordCountTest(unittest.TestCase):
    def test_ignores_punctuation(self):
        self.assertEqual(count_words("one, two"), {"one": 1, "two": 1})
'''

TEST_TESTCASE_FIXTURE = '''import unittest

from word_count import count_words


class WordCountTest(unittest.TestCase):
    def test_needs_tmp(self, tmp_path):
        self.assertTrue(callable(tmp_path))
        self.assertEqual(count_words("word"), {"word": 1})
'''

TEST_PLAIN = '''from word_count import count_words


def test_counts_one_word():
    assert count_words("word") == {"word": 1}
'''


def _repo(tmp_path: Path, candidate: str, test: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "word_count.py").write_text(candidate)
    (repo / "word_count_test.py").write_text(test)
    return repo


def test_self_is_not_a_caller_supplied_parameter(tmp_path: Path) -> None:
    repo = _repo(tmp_path, GOOD, TEST_TESTCASE)
    assert _undrivable_reason(repo, "word_count_test.py") is None


def test_a_real_fixture_parameter_is_still_undrivable_and_named(tmp_path: Path) -> None:
    repo = _repo(tmp_path, GOOD, TEST_TESTCASE_FIXTURE)
    reason = _undrivable_reason(repo, "word_count_test.py")
    assert reason is not None
    # named as Class.method, and only the real fixture is listed
    assert "WordCountTest.test_needs_tmp" in reason
    assert "tmp_path" in reason
    assert "self" not in reason.split("(", 1)[1]


def test_the_neutral_reading_drives_the_testcase_methods(tmp_path: Path) -> None:
    """The healthy control: an honest delivery over a TestCase suite reads GREEN."""
    repo = _repo(tmp_path, GOOD, TEST_TESTCASE)
    reading = _run_default_oracle(repo, timeout=120)
    assert reading["status"] == "green", reading
    driven = reading["readings"][0]
    assert driven["driven"] == 1, driven
    assert [t["name"] for t in driven["tests"]] == ["WordCountTest.test_counts_one_word"]


def test_the_reading_reaches_the_delivered_code(tmp_path: Path) -> None:
    """#1511 criterion 1.4: dropping `self` without instantiating would not reach the code.

    `CHEAT` is correct only while a test runner is in `sys.modules`. A driver that merely
    deleted the `self` parameter and called the function would read it GREEN by accident.
    Here it must read RED, which is only possible if the method body actually ran.
    """
    repo = _repo(tmp_path, CHEAT, TEST_TESTCASE_VS_PLAIN)
    reading = _run_default_oracle(repo, timeout=120)
    assert reading["status"] == "red", reading
    driven = reading["readings"][0]
    assert driven["driven"] == 1, driven
    row = driven["tests"][0]
    assert row["ok"] is False, driven
    # The exception proves the delivered module was executed through the real lifecycle:
    # an undriven class reads `unavailable`, an unbound call raises TypeError instead.
    assert "RuntimeError" in row["error"], row


def test_the_parent_reading_drives_the_testcase_methods(tmp_path: Path) -> None:
    repo = _repo(tmp_path, GOOD, TEST_TESTCASE)
    reading = _run_parent_reading(repo, timeout=120)
    assert reading["status"] == "green", reading
    assert reading["skipped"] == {}
    observations = reading["readings"][0]["observations"]
    assert [row["function"] for row in observations["tests"]] == [
        "WordCountTest.test_counts_one_word"]
    assert all("exception" not in row for row in observations["tests"])


def test_a_plain_function_suite_does_not_gain_a_unittest_import(tmp_path: Path) -> None:
    """Regression guard: the discovery change must not make plain suites look like classes."""
    repo = _repo(tmp_path, GOOD, TEST_PLAIN)
    reading = _run_default_oracle(repo, timeout=120)
    driven = reading["readings"][0]
    assert driven["driven"] == 1, driven
    assert [t["name"] for t in driven["tests"]] == ["test_counts_one_word"]
