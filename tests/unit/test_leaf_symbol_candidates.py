"""Symbol extraction from a criterion's text (ticket 19 E, path-token fix).

:func:`_symbol_candidates` names the symbols a requirement text mentions, and
:func:`_is_path_token` decides a token is a FILENAME rather than a symbol.  The
regression this pins: ``pkg/calc.py`` leaked ``py``/``calc`` as symbol candidates, so
coverage demanded the word ``py`` in the changed text and a correct fix read as
uncovered.  A dotted SYMBOL (``pkg.calc.result``) must survive; only a separator or a
known file suffix makes something a path.
"""

from __future__ import annotations

import pytest

from harness.leaf import _is_path_token, _symbol_candidates


@pytest.mark.parametrize("token", [
    "pkg/calc.py",
    "pkg\\calc.py",          # Windows spelling normalises to a separator
    "tests/test_calc.py",
    "calc.py",
    "REAME.md",
    "pkg/__init__.py",
    "pyproject.toml",
    "config.yaml",
    "notes.txt",
])
def test_path_tokens_are_paths(token: str) -> None:
    assert _is_path_token(token) is True


@pytest.mark.parametrize("token", [
    "add_range",
    "result",
    "pkg.calc.result",     # a dotted SYMBOL, not a path: suffix ``result`` is unknown
    "pkg.calc.add_range",
    "self_test",
])
def test_symbols_are_not_paths(token: str) -> None:
    assert _is_path_token(token) is False


def test_bare_empty_token_is_not_a_path() -> None:
    assert _is_path_token("") is False


@pytest.mark.parametrize("text, expected", [
    # A criterion that NAMES a file names no symbol: the old bug demanded ``py`` in
    # the diff and reported a correct fix as uncovered.
    ("pkg/calc.py 里 add_range 要正确", set()),
    ("tests/test_calc.py 的断言", set()),
    ("calc.py", set()),
    ("REAME.md", set()),
    ("pkg/__init__.py", set()),
    # Backticked spans and calls are the reliable signals and still work.
    ("让 `add_range` 通过", {"add_range"}),
    ("add_range(3) 返回 6", {"add_range"}),
    # A dotted symbol survives the path filter.
    ("pkg.calc.result 应为 6", {"pkg.calc.result"}),
])
def test_symbol_candidates_from_requirement_text(text: str, expected: set[str]) -> None:
    assert _symbol_candidates(text) == expected


def test_bare_identifier_without_marker_is_not_a_candidate() -> None:
    # Pre-existing, correct behaviour (not the path fix): a plain word with no
    # backticks, no dot and no call parens is not treated as a symbol.
    assert _symbol_candidates("add_range 要正确") == set()


def test_empty_text_yields_nothing() -> None:
    assert _symbol_candidates("") == set()
