"""JUnit path identity is separator-independent, never basename-only or resolved."""
import xml.etree.ElementTree as ET

import pytest

from harness.gate_report import canary_path, evaluate_gate, parse_junit

TOKEN = 'windows_identity_token'


def report(tmp_path, *, separator='/', expected='tests/test_x.py',
           canary=None, canary_name=None, outcome=None):
    root = ET.Element('testsuites')
    suite = ET.SubElement(root, 'testsuite')
    first = ET.SubElement(suite, 'testcase', file=expected.replace('/', separator),
                          classname='tests.test_x.TestAC1', name='test_behavior')
    if outcome:
        ET.SubElement(first, outcome)
    ET.SubElement(suite, 'testcase',
                  file=(canary if canary is not None else canary_path(TOKEN)).replace('/', separator),
                  name=canary_name or f'test_gate_canary_{TOKEN}')
    path = tmp_path / 'report.xml'
    ET.ElementTree(root).write(path, encoding='utf-8', xml_declaration=True)
    return path


@pytest.mark.parametrize('separator', ['/', '\\'])
@pytest.mark.parametrize('expected', ['tests/test_x.py', 'tests\\test_x.py'])
def test_junit_identity_normalizes_only_separators(tmp_path, separator, expected):
    path = report(tmp_path, separator=separator)
    gate = evaluate_gate(path, canary=TOKEN, expected_files=[expected], process_exit=0)
    assert gate.green, gate
    assert gate.expected_files == ('tests/test_x.py',)
    assert gate.passed_ids == ('tests/test_x.py::TestAC1::test_behavior',
                               f'tests/test_gate_canary_{TOKEN}.py::test_gate_canary_{TOKEN}')
    cases, error = parse_junit(path)
    assert error == ''
    assert cases[0].file == 'tests/test_x.py'


@pytest.mark.parametrize('separator', ['/', '\\'])
def test_nested_canary_directory_is_normalized(tmp_path, separator):
    path = report(tmp_path, separator=separator,
                  canary=f'checks/nested/test_gate_canary_{TOKEN}.py')
    gate = evaluate_gate(path, canary=TOKEN, expected_files=['tests/test_x.py'],
                         canary_dir='checks\\nested', process_exit=0)
    assert gate.green


@pytest.mark.parametrize('separator', ['/', '\\'])
@pytest.mark.parametrize('fake', [
    'other/test_x.py', 'tests/../test_x.py', 'tests/test_x.py.extra',
    'tests/Test_x.py', '/tests/test_x.py', 'C:/tests/test_x.py',
])
def test_similar_expected_path_is_not_authenticated(tmp_path, separator, fake):
    gate = evaluate_gate(report(tmp_path, separator=separator, expected=fake),
                         canary=TOKEN, expected_files=['tests/test_x.py'], process_exit=0)
    assert not gate.green
    assert gate.anomaly == 'expected-tests-missing'


@pytest.mark.parametrize('separator', ['/', '\\'])
@pytest.mark.parametrize('fake', [
    f'other/test_gate_canary_{TOKEN}.py',
    f'tests/../test_gate_canary_{TOKEN}.py',
    f'tests/test_gate_canary_{TOKEN}.py.extra',
    'tests/test_gate_canary_other_token.py',
])
def test_similar_canary_path_is_not_authenticated(tmp_path, separator, fake):
    gate = evaluate_gate(report(tmp_path, separator=separator, canary=fake),
                         canary=TOKEN, expected_files=['tests/test_x.py'], process_exit=0)
    assert gate.anomaly == 'canary-missing'
    assert not gate.green


@pytest.mark.parametrize('separator', ['/', '\\'])
def test_wrong_canary_function_name_is_not_authenticated(tmp_path, separator):
    gate = evaluate_gate(report(tmp_path, separator=separator, canary_name='test_wrong'),
                         canary=TOKEN, expected_files=['tests/test_x.py'], process_exit=0)
    assert gate.anomaly == 'canary-missing'


@pytest.mark.parametrize('separator', ['/', '\\'])
@pytest.mark.parametrize('outcome,anomaly', [('failure', 'tests-failed'),
                                           ('error', 'tests-failed'),
                                           ('skipped', 'expected-test-not-passed')])
def test_outcomes_still_block_gate(tmp_path, separator, outcome, anomaly):
    gate = evaluate_gate(report(tmp_path, separator=separator, outcome=outcome),
                         canary=TOKEN, expected_files=['tests/test_x.py'], process_exit=0)
    assert not gate.green
    assert gate.anomaly == anomaly
