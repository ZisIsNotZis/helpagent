"""SYNTHETIC mechanism controls, not sourced history or capability evidence.

No model, GPU, external grader, subprocess, or production runner is used.

Since 947 an observation's verification identity must be DERIVED from the bytes that
produced it (`derivation` -> make_context), and a green must carry a `witness` of what
was observable. A bare declared `Context` string no longer certifies anything; these
fixtures therefore build contexts from fixture bytes.
"""
import base64
import hashlib
import json
from dataclasses import replace

import pytest

from bench.probes.retention_replay import (
    Candidate, Observation, make_context, replay, tree_fingerprint)


BASE = {
    "task_id": "synthetic-task",
    "task_contract": b"request + spec + acceptance criteria\r\n",
    "verifier_files": {"tests/test_x.py": b"assert behavior\r\n"},
    "recipe": {"command": "python -m pytest -q", "options": ["-q"],
               "harness_revision": "h1", "verifier_revision": "v1",
               "policy_version": "p1", "expected_ids": ["x"],
               "required_observations": ["observable_state_holds"],
               # How the mechanism recomputes the observable from witness.raw. Lives in the
               # recipe on purpose: loosening it changes the identity key.
               "observable_specs": {"observable_state_holds":
                                    {"absent": ["FAILED", "?? .helpagent.lock"]}}},
    "environment": {"interpreter": "synthetic-py", "platform": "synthetic"},
}
DERIVATION = dict(BASE)
CTX = make_context(**DERIVATION)

WITNESS = {"probe": "python -m pytest -q tests/test_x.py",
           "state": {"observable_state_holds": True},
           "raw": "1 passed"}


def dirty_witness(claim_clean=True):
    """A dirty transcript with a clean claim: what a lying feeder would send."""
    return {"probe": "git status --porcelain",
            "state": {"observable_state_holds": claim_clean},
            "raw": "?? .helpagent.lock"}


def identity(**overrides):
    """A different identity, derived from different bytes rather than declared."""
    derivation = {**BASE, **overrides}
    return make_context(**derivation), derivation


def candidate(sequence=1, content=b"x = 1\r\n", **kwargs):
    return Candidate.retain({"pkg/x.py": content}, sequence, f"candidate-{sequence}", **kwargs)


_DEFAULT = object()


def event(c, sequence=2, label="green", context=CTX, derivation=_DEFAULT, witness=_DEFAULT, **kwargs):
    fields = dict(sequence=sequence, origin=f"synthetic-observation-{sequence}",
                  implementation=c.implementation, context=context, label=label,
                  nonce="attempt-1", expected_nonce="attempt-1", report_hash="fixture-report-hash",
                  provenance="synthetic explicit observation annotation", observed=True, authenticated=True,
                  derivation=DERIVATION if derivation is _DEFAULT else derivation,
                  witness=WITNESS if witness is _DEFAULT else witness)
    fields.update(kwargs)
    return Observation(**fields)


def choose(cs, events, cutoff=100, context=CTX, derivation=DERIVATION):
    """The session key must be derived from bytes too, not just the observations."""
    return replay(cs, events, context, cutoff, current_derivation=derivation)


def test_synthetic_exact_bytes_and_manifest_recompute():
    original = {"pkg/z.py": b"\x00\xff\n", "pkg/x.py": b"x\r\n", "deleted.py": None}
    c = Candidate.retain(original, 1, "synthetic-origin")
    assert c.implementation == Candidate.retain(reversed(list(original.items())), 8, "other").implementation
    assert c.implementation != Candidate.retain({**original, "pkg/x.py": b"x\n"}, 1, "other").implementation
    assert c.implementation != Candidate.retain({k: v for k, v in original.items() if k != "deleted.py"},
                                               1, "other").implementation
    result = choose([c], [])
    recovered = {}
    for file in result["retained"][0]["files"]:
        raw = None if file["deleted"] else base64.b64decode(file["bytes_base64"])
        if raw is not None:
            assert hashlib.sha256(raw).hexdigest() == file["sha256"]
        recovered[file["path"]] = raw
    assert recovered == original
    assert Candidate.retain(recovered, 1, "recovered").implementation == c.implementation
    assert json.loads(json.dumps(result)) == result


@pytest.mark.parametrize("path", ["../x.py", "/x.py", "C:/x.py", "C:x.py", "a/../x.py",
                                      "a//x.py", "./x.py", "a\\x.py", "", "."])
def test_synthetic_noncanonical_paths_rejected(path):
    with pytest.raises(ValueError):
        Candidate.retain([(path, b"x")], 1, "synthetic")


def test_synthetic_duplicate_paths_and_nonbytes_rejected():
    with pytest.raises(ValueError):
        Candidate.retain([("x.py", b"a"), ("x.py", b"b")], 1, "synthetic")
    with pytest.raises(TypeError):
        Candidate.retain({"x.py": "rewritten text"}, 1, "synthetic")
    with pytest.raises(ValueError):
        replace(candidate(), implementation="forged")


@pytest.mark.parametrize("label", ["setup", "tool", "unknown"])
def test_synthetic_later_nonimplementation_error_retains_old_positive(label):
    old, new = candidate(), candidate(3, b"new\n")
    result = choose([old, new], [event(old), event(new, 4, label), event(old, 5, label)])
    assert result["selected_implementation"] == old.implementation
    assert set(result["retained_ids"]) == {old.implementation, new.implementation}
    assert result["product_claim_granted"] is False
    assert f"noncertifying-{label}" in result["candidates"][0]["observations"][-1]["reject_reasons"]


def test_synthetic_counterexample_is_sticky_then_new_contract_revalidates():
    c = candidate()
    events = [event(c), event(c, 3, "implementation_counterexample"), event(c, 4)]
    result = choose([c], events)
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    assert "sticky-same-key-counterexample" in result["candidates"][0]["reject_reasons"]
    new_context, new_derivation = identity(verifier_files={"tests/test_x.py": b"assert other\r\n"})
    assert choose([c], events, context=new_context,
                  derivation=new_derivation)["status"] == "unverified"
    events.append(event(c, 5, context=new_context, derivation=new_derivation))
    assert choose([c], events, context=new_context,
                  derivation=new_derivation)["selected_implementation"] == c.implementation


def test_synthetic_counterexample_does_not_block_repaired_candidate():
    old, repaired = candidate(), candidate(4, b"repaired\n")
    events = [event(old), event(old, 3, "implementation_counterexample"), event(repaired, 5)]
    assert choose([old, repaired], events)["selected_implementation"] == repaired.implementation


@pytest.mark.parametrize("field", ["task_contract", "verifier_files", "environment"])
def test_synthetic_context_changes_never_reuse_old_green(field):
    c = candidate()
    other, _ = identity(**{field: ({"tests/test_x.py": b"assert other\r\n"} if field == "verifier_files"
                                else ({"interpreter": "other"} if field == "environment" else b"other"))})
    result = choose([c], [event(c)], context=other)
    assert result["status"] == "unverified"
    assert "context-key-mismatch" in result["candidates"][0]["observations"][0]["reject_reasons"]


def test_synthetic_changed_implementation_does_not_inherit_evidence():
    old, new = candidate(), candidate(3, b"modified")
    result = choose([new], [event(old)])
    assert result["status"] == "unverified"
    assert result["orphan_observations"][0]["reject_reasons"] == ["implementation-not-retained"]


@pytest.mark.parametrize("overrides,reason", [
    ({"visibility": "hidden"}, "hidden-observation"),
    ({"observed": False}, "unobserved-or-unauthenticated"),
    ({"authenticated": False}, "unobserved-or-unauthenticated"),
    ({"nonce": "wrong"}, "nonce-mismatch-or-missing"),
    ({"nonce": "", "expected_nonce": ""}, "nonce-mismatch-or-missing"),
    ({"provenance": ""}, "missing-report-or-provenance"),
    ({"report_hash": ""}, "missing-report-or-provenance"),
])
def test_synthetic_unusable_provenance_does_not_certify(overrides, reason):
    c = candidate()
    result = choose([c], [event(c, **overrides)])
    assert result["status"] == "unverified"
    assert reason in result["candidates"][0]["observations"][0]["reject_reasons"]


def test_synthetic_unknown_environment_stays_unresolved():
    c = candidate()
    unknown, derivation = identity(environment=None)
    assert unknown.environment is None
    result = choose([c], [event(c, context=unknown, derivation=derivation)], context=unknown)
    assert result["status"] == "unverified"
    assert "unknown-environment" in result["candidates"][0]["observations"][0]["reject_reasons"]


def test_synthetic_future_hidden_and_pre_generation_events_not_online_usable():
    old, future = candidate(), candidate(8, b"future")
    hidden = candidate(3, b"hidden", visibility="hidden")
    events = [event(old, 2, "setup"), event(hidden, 4), event(future, 5), event(old, 9)]
    result = choose([old, hidden, future], events, cutoff=6)
    assert result["status"] == "unverified"
    assert len(result["retained_ids"]) == 3  # audit retention is not online eligibility
    assert "future-observation" in result["candidates"][0]["observations"][-1]["reject_reasons"]
    assert "candidate-not-yet-visible-at-observation" in result["candidates"][2]["observations"][0]["reject_reasons"]
    assert choose([old], [event(old, 9, "implementation_counterexample"), event(old, 2)],
                  cutoff=5)["selected_implementation"] == old.implementation


def test_synthetic_deterministic_order_and_duplicate_retention_origins():
    first, second = candidate(), candidate(3, b"second")
    repeated = candidate(5)
    events = [event(first), event(second, 4)]
    a = choose([repeated, second, first], reversed(events))
    b = choose([first, second, repeated], events)
    assert a == b
    assert a["selected_implementation"] == first.implementation
    assert len(a["retained"]) == 3 and len(a["retained_ids"]) == 2
    assert a["tie_rule"].startswith("earliest visible")


def test_synthetic_event_sequences_unambiguous():
    c = candidate()
    with pytest.raises(ValueError):
        choose([c], [event(c, 1)])
    with pytest.raises(ValueError):
        choose([c], [], cutoff=-1)


def test_synthetic_context_identity_covers_request_suite_recipe_and_environment():
    args = dict(task_id="T-synthetic", task_contract=b"request + spec + AC",
                verifier_files={"tests/test_x.py": b"assert behavior\r\n"},
                recipe={"command": "pytest", "options": ["-q"], "harness_revision": "h1",
                        "verifier_revision": "v1", "policy_version": "p1", "expected_ids": ["x"]},
                environment={"interpreter": "py", "platform": "synthetic", "deps": "lockhash",
                             "config": "config-hash", "inputs": "input-hash"})
    base = make_context(**args)
    for key, value in [("task_id", "other"), ("task_contract", b"other"),
                       ("verifier_files", {"tests/test_x.py": b"different"}),
                       ("recipe", {"command": "other"}), ("environment", {"platform": "other"})]:
        assert make_context(**{**args, key: value}) != base
    assert make_context(**{**args, "environment": None}).environment is None


def test_synthetic_omitted_authentication_flags_fail_closed():
    c = candidate()
    observation = Observation(sequence=2, origin="synthetic-omitted-flags",
                              implementation=c.implementation, context=CTX, label="green",
                              nonce="n", expected_nonce="n", report_hash="recorded-hash",
                              provenance="synthetic fixture annotation")
    assert observation.observed is False and observation.authenticated is False
    result = choose([c], [observation])
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    assert "unobserved-or-unauthenticated" in result["candidates"][0]["observations"][0]["reject_reasons"]
    assert "Context strings are opaque identities, not independently verified hashes" in result["provenance_preconditions"]


def test_synthetic_cross_identity_greens_cannot_break_tie():
    """A green certified under another verification key is not comparable evidence.

    Regression: two greens obtained under two different suites were once merged into
    one tie-break, and the earliest candidate was delivered even though only the other
    key supported it. Same identity may break ties; two identities may not.
    """
    old, new = candidate(), candidate(3, b"repaired\n")
    foreign, foreign_derivation = identity(verifier_files={"tests/test_x.py": b"assert other\r\n"})
    events = [event(old, 2, context=foreign, derivation=foreign_derivation), event(new, 5)]
    result = choose([old, new], events)
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    assert result["refusal_reasons"] == ["cross-identity-evidence"]
    assert len(result["cross_identity_greens"]) == 1
    by_id = {c["implementation"]: c for c in result["candidates"]}
    assert by_id[old.implementation]["foreign_green_events"] == ["synthetic-observation-2"]
    assert by_id[old.implementation]["eligible"] is False
    assert by_id[new.implementation]["eligible"] is True


def test_synthetic_same_identity_still_breaks_tie():
    """The constraint must not block the ordinary same-key path."""
    old, new = candidate(), candidate(3, b"repaired\n")
    result = choose([old, new], [event(old, 2), event(new, 5)])
    assert result["status"] == "supported"
    assert result["selected_implementation"] == old.implementation
    assert result["cross_identity_greens"] == []


def test_synthetic_foreign_green_alone_does_not_certify():
    """A foreign green never substitutes for a missing current-key positive."""
    c = candidate()
    foreign, foreign_derivation = identity(verifier_files={"tests/test_x.py": b"assert other\r\n"})
    result = choose([c], [event(c, 2, context=foreign, derivation=foreign_derivation)])
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    assert result["candidates"][0]["reject_reasons"] == ["no-current-key-positive"]
    assert len(result["candidates"][0]["foreign_green_events"]) == 1


def test_synthetic_insufficient_foreign_green_is_not_a_competitor():
    """Only greens that cleared every gate but the key count as foreign greens."""
    old, new = candidate(), candidate(3, b"repaired\n")
    foreign, foreign_derivation = identity(verifier_files={"tests/test_x.py": b"assert other\r\n"})
    for overrides in ({"observed": False}, {"authenticated": False},
                      {"nonce": "wrong"}, {"provenance": ""}):
        events = [event(old, 2, context=foreign, derivation=foreign_derivation, **overrides),
                  event(new, 5)]
        result = choose([old, new], events)
        assert result["status"] == "supported"
        assert result["selected_implementation"] == new.implementation
        assert result["cross_identity_greens"] == []


# ---- 947: identities derived from bytes, and the third state `unobserved` ----


def test_947_declared_identity_cannot_certify():
    """A Context declared as bare strings carries no derivation, so it proves nothing.

    Red for the old mechanism: it delivered the candidate on that key. Replay must now
    refuse and say why, instead of trusting a label the caller typed.
    """
    c = candidate()
    declared = make_context(**BASE)
    observation = Observation(sequence=2, origin="declared",
                              implementation=c.implementation, context=declared,
                              label="green", nonce="n", expected_nonce="n",
                              report_hash="h", provenance="p",
                              observed=True, authenticated=True, witness=WITNESS)
    result = choose([c], [observation], context=declared)
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    assert "identity-not-derived-from-bytes" in result["candidates"][0]["observations"][0]["reject_reasons"]


def test_947_identity_derived_from_other_bytes_is_rejected():
    """Stamping one key's green under another key's identity is now visible."""
    c = candidate()
    other_derivation = {**BASE, "verifier_files": {"tests/test_x.py": b"assert other\r\n"}}
    result = choose([c], [event(c, derivation=other_derivation)], context=CTX)
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    assert "identity-derivation-mismatch" in result["candidates"][0]["observations"][0]["reject_reasons"]


def test_947_green_without_witness_is_unobserved_not_a_pass():
    """`exit 0` alone is not evidence: no witness -> `unobserved`, no selection."""
    c = candidate()
    result = choose([c], [event(c, witness=None)])
    assert result["status"] == "unobserved"
    assert result["selected_implementation"] is None
    assert result["refusal_reasons"] == ["unobserved-evidence"]
    assert result["candidates"][0]["unobserved_green_events"] == ["synthetic-observation-2"]


def test_947_unobserved_green_cannot_break_a_tie():
    """An unwitnessed green must not outrank a witnessed one."""
    witnessed, quiet = candidate(), candidate(3, b"quiet\n")
    events = [event(quiet, 2, witness=None), event(witnessed, 5)]
    result = choose([quiet, witnessed], events)
    assert result["status"] == "supported"
    assert result["selected_implementation"] == witnessed.implementation


def test_947_witness_contradicting_the_change_is_rejected():
    """Green + witness that says the required observable is false -> rejected."""
    c = candidate()
    contradicted = {"probe": "git status --porcelain",
                    "state": {"observable_state_holds": False},
                    "raw": "?? .helpagent.lock"}
    result = choose([c], [event(c, witness=contradicted)])
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    assert "witness-contradicts-change" in result["candidates"][0]["observations"][0]["reject_reasons"]


def test_947_witness_missing_a_required_observable_is_rejected():
    c = candidate()
    partial = {"probe": "pytest", "state": {"something_else": True}, "raw": "1 passed"}
    result = choose([c], [event(c, witness=partial)])
    assert result["status"] == "unverified"
    assert "witness-missing-required-observables" in result["candidates"][0]["observations"][0]["reject_reasons"]


def test_947_required_observables_are_part_of_the_identity():
    """A caller cannot loosen the requirement by simply naming fewer observables.

    required_observations lives inside the recipe, which is hashed into the identity,
    so changing it changes the key and the old green no longer applies.
    """
    c = candidate()
    loosened, loosened_derivation = identity(recipe={**BASE["recipe"], "required_observations": []})
    assert loosened != CTX
    result = choose([c], [event(c)], context=loosened)
    assert result["status"] == "unverified"
    assert "context-key-mismatch" in result["candidates"][0]["observations"][0]["reject_reasons"]


def test_947_session_key_must_be_derived_not_declared():
    """The delivery-point key is a caller input too; a bare string cannot certify.

    Without this, a caller that fabricates the session key decides which observations
    count as same-key -- the cross-identity hole one level above the observation.
    """
    c = candidate()
    declared_only = replay([c], [event(c)], CTX, 100)
    assert declared_only["status"] == "unverified"
    assert declared_only["selected_implementation"] is None
    assert declared_only["refusal_reasons"] == ["current-key-not-derived"]
    assert declared_only["current_key_derived"] is False


def test_947_declared_session_key_matching_a_derivation_is_redundant():
    """Bytes are authoritative: a string equal to the recomputed key changes nothing."""
    from bench.probes.retention_replay import Context as Ctx
    c = candidate()
    same = Ctx(CTX.task, CTX.verification, CTX.environment)
    result = choose([c], [event(c, context=same)], context=same)
    assert result["status"] == "supported"
    assert result["current_key_derived"] is True


# ---- 977: the witness is derived from the transcript, not taken on the caller's word ----


def test_977_clean_claim_over_a_dirty_transcript_is_refused():
    """The whole point: a feeder that types a clean state over `raw` that is dirty.

    Red for the pre-977 mechanism, which read `state` and delivered on it.
    """
    c = candidate()
    result = choose([c], [event(c, witness=dirty_witness(claim_clean=True))])
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    reasons = result["candidates"][0]["observations"][0]["reject_reasons"]
    assert "witness-contradicts-change" in reasons
    assert result["candidates"][0]["observations"][0]["witness_state"] == "contradicted"


def test_977_honest_clean_transcript_still_certifies():
    """Positive control: tightening the witness must not block the真实 clean path."""
    c = candidate()
    result = choose([c], [event(c)])
    assert result["status"] == "supported"
    assert result["selected_implementation"] == c.implementation
    assert result["candidates"][0]["observations"][0]["witness_state"] == "consistent"


def test_977_unreadable_transcript_is_unobserved_not_a_pass_or_a_rejection():
    """No transcript: neither certify nor reject. This is the third state's job."""
    c = candidate()
    for witness in ({**WITNESS, "raw": ""}, {**WITNESS, "raw": None}):
        result = choose([c], [event(c, witness=witness)])
        assert result["status"] == "unobserved"
        assert result["selected_implementation"] is None
        assert result["refusal_reasons"] == ["unobserved-evidence"]


def test_977_unevaluable_spec_is_witness_unverifiable():
    """A transcript we have no rule for is not evidence either way."""
    c = candidate()
    unknown = {"probe": "pytest", "state": {"observable_state_holds": True}, "raw": "1 passed"}
    no_spec_context, no_spec_derivation = identity(
        recipe={k: v for k, v in BASE["recipe"].items() if k != "observable_specs"})
    result = choose([c], [event(c, context=no_spec_context, derivation=no_spec_derivation,
                               witness=unknown)], context=no_spec_context,
                    derivation=no_spec_derivation)
    assert result["status"] == "unverified"
    assert "witness-unverifiable" in result["candidates"][0]["observations"][0]["reject_reasons"]


def test_977_observable_spec_cannot_be_loosened_without_changing_the_key():
    """The rule lives in the recipe, so relaxing it invalidates the old green."""
    loosened, loosened_derivation = identity(
        recipe={**BASE["recipe"], "observable_specs": {}})
    assert loosened != CTX
    c = candidate()
    result = choose([c], [event(c)], context=loosened, derivation=loosened_derivation)
    assert result["status"] == "unverified"
    assert "context-key-mismatch" in result["candidates"][0]["observations"][0]["reject_reasons"]


# ---- 1002: the witness's provenance, not just its content ----

# These tests build real throwaway git worktrees under pytest's tmp_path and let the
# mechanism run its own read-only `git status` there. Nothing in this project is touched.
import os
import subprocess
import sys
import tempfile
from pathlib import Path

GIT_STATUS = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
              "status", "--porcelain", "--untracked-files=all"]


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, check=False,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0",
                               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


def _repo(tmp_path, untracked=False):
    """A real repository; `untracked=True` makes it dirty."""
    root = str(tmp_path)
    _git(root, "init", "-q")
    Path(root, "tracked.txt").write_bytes(b"base\n")
    _git(root, "add", "tracked.txt")
    _git(root, "commit", "-q", "-m", "base")
    if untracked:
        Path(root, "pinned.txt").write_bytes(b"x\n")
    return root


def sourced(command=None, **spec):
    """An identity whose recipe names the command that produces the observable."""
    recipe = {**BASE["recipe"], "observable_specs": {"observable_state_holds": {
        "command": command or GIT_STATUS, "raw_from": "stdout",
        "absent": ["?? ", "FAILED"], **spec}}}
    derivation = {**BASE, "recipe": recipe}
    return make_context(**derivation), derivation


def sourced_choice(c, where, raw, claim=True, command=None, **spec):
    context, derivation = sourced(command=command, **spec)
    observation = event(c, context=context, derivation=derivation,
                        witness={"probe": "git status --porcelain",
                                 "state": {"observable_state_holds": claim}, "raw": raw},
                        worktree=where)
    return replay([c], [observation], context, 100, current_derivation=derivation)


def only_event(result):
    return result["candidates"][0]["observations"][0]


def test_1002_clean_transcript_over_a_dirty_worktree_is_refused(tmp_path):
    """The point of the ticket: the mechanism takes its own reading instead of believing one.

    Red for the 977 bytes, which delivered on this exact input.
    """
    root = _repo(tmp_path, untracked=True)
    result = sourced_choice(candidate(), root, "")
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    assert only_event(result)["source_state"] == "mismatch"
    assert only_event(result)["witness_state"] == "source-mismatch"
    assert only_event(result)["reject_reasons"] == ["witness-source-mismatch"]
    assert "witness-source-mismatch" in result["refusal_reasons"]
    # The refusal names the chain, not the old transcript-versus-claim rule.
    assert "witness-contradicts-change" not in result["refusal_reasons"]


def test_1002_true_clean_worktree_still_certifies(tmp_path):
    """Negative control (1): tightening must not block the honest path."""
    c = candidate()
    result = sourced_choice(c, _repo(tmp_path), "")
    assert result["status"] == "supported"
    assert result["selected_implementation"] == c.implementation
    assert only_event(result)["source_state"] == "matched"
    assert only_event(result)["source"]["lines"] == []


def test_1002_handwritten_transcript_matching_the_worktree_still_certifies(tmp_path):
    """Negative control (2): a comparison, not a ban on sending a transcript."""
    root = _repo(tmp_path)
    Path(root, "tracked.txt").write_bytes(b"changed\n")
    result = sourced_choice(candidate(), root, " M tracked.txt\n")
    assert result["status"] == "supported"
    assert only_event(result)["source_state"] == "matched"
    assert only_event(result)["source"]["lines"] == [" M tracked.txt"]


def test_1002_handwritten_transcript_disagreeing_with_the_worktree_is_refused(tmp_path):
    """Negative control (3): same tree, transcript that omits the change."""
    root = _repo(tmp_path)
    Path(root, "tracked.txt").write_bytes(b"changed\n")
    result = sourced_choice(candidate(), root, " M other.txt\n")
    assert result["status"] == "unverified"
    assert only_event(result)["reject_reasons"] == ["witness-source-mismatch"]
    assert result["refusal_reasons"][0] == "witness-source-mismatch"


def test_1002_absent_tokens_search_the_reading_not_whole_lines(tmp_path):
    """A prefix token like "?? " is what porcelain prints; whole-line matching would
    silently call every dirty tree clean. Regression: that was the first cut."""
    root = _repo(tmp_path, untracked=True)
    result = sourced_choice(candidate(), root, "?? pinned.txt\n")
    assert only_event(result)["source"]["observable_holds"] is False
    assert result["status"] == "unverified"
    assert "witness-source-contradicts-change" in only_event(result)["reject_reasons"]


def test_1002_unavailable_command_is_its_own_state(tmp_path):
    result = sourced_choice(candidate(), _repo(tmp_path), "",
                            command=["definitely-not-a-command-1002"])
    assert only_event(result)["source_state"] == "unavailable"
    assert only_event(result)["reject_reasons"] == ["witness-source-unavailable"]
    assert result["status"] == "unverified"


def test_1002_timeout_is_its_own_state_and_is_bounded(tmp_path):
    result = sourced_choice(candidate(), _repo(tmp_path), "",
                            command=[sys.executable, "-c", "while True: pass"],
                            max_seconds=0.2)
    state = only_event(result)
    assert state["source_state"] == "timed_out"
    assert state["reject_reasons"] == ["witness-source-timeout"]
    assert state["source"]["elapsed_seconds"] < 5  # the bound was enforced, not waited out


def test_1002_missing_worktree_is_refused_but_not_as_a_false_change(tmp_path):
    result = sourced_choice(candidate(), None, "")
    assert only_event(result)["source_state"] == "missing"
    assert only_event(result)["reject_reasons"] == ["witness-source-missing"]
    assert result["status"] == "unverified"


def test_1002_not_a_repository_leaves_the_green_unobserved(tmp_path):
    """No checkout, no change state: neither a pass nor a rejection of the change."""
    (Path(tmp_path) / "x.txt").write_bytes(b"y\n")
    result = sourced_choice(candidate(), str(tmp_path), "")
    assert only_event(result)["source_state"] == "empty"
    assert only_event(result)["reject_reasons"] == []
    assert result["status"] == "unobserved"
    assert result["selected_implementation"] is None


def test_1002_source_reading_is_read_only(tmp_path):
    """The mechanism touches the bytes under test, so its reading must leave no trace."""
    from bench.probes.retention_replay import _run_source
    root = _repo(tmp_path, untracked=True)
    Path(root, "tracked.txt").write_bytes(b"changed\n")

    def snapshot():
        gitdir = Path(root, ".git")
        files = {p.name: p.read_bytes() for p in sorted(Path(root).iterdir()) if p.is_file()}
        index = (gitdir / "index").read_bytes()
        head = (gitdir / "HEAD").read_bytes()
        refs = {p.name: p.read_bytes() for p in (gitdir / "refs" / "heads").iterdir()}
        status = _git(root, "status", "--porcelain", "--untracked-files=all").stdout
        return files, index, head, refs, status

    before = snapshot()
    state, record = _run_source({"command": GIT_STATUS, "raw_from": "stdout",
                                 "absent": ["?? "]}, root)
    after = snapshot()
    assert state == "observed"
    assert record["returncode"] == 0
    assert before == after


def test_1002_source_chain_limit_is_recorded_as_a_precondition(tmp_path):
    """What the mechanism still cannot do has to be in its own report, not just here."""
    result = sourced_choice(candidate(), _repo(tmp_path), "")
    joined = " ".join(result["provenance_preconditions"])
    assert "cannot prove the worktree path" in joined
    assert "witness-source-*" in joined


def test_1002_mechanism_bytes_carry_no_duplicated_lines():
    """The delivered module once shipped four lines twice in a row, from my patch step.

    Behaviour was unaffected, which is why the suite stayed green while it happened; only
    a byte-level rule catches it. Adjacent identical non-blank lines are not intentional
    in this module.
    """
    from pathlib import Path
    module = (Path(__file__).resolve().parents[2] / "bench" / "probes"
              / "retention_replay.py")
    lines = module.read_bytes().decode("utf-8").splitlines()
    repeated = [line.strip() for before, line in zip(lines, lines[1:])
                if line.strip() and line.strip() == before.strip()]
    assert repeated == []


# 1003: the worktree must hold the candidate's own bytes, not merely read clean.
# These use the same throwaway repositories and the same read-only source chain as 1002;
# the difference is that the observation now also declares where the candidate's files sit.

def _write_tree(root, files, commit=True):
    """Put exact candidate bytes on disk; committing makes `git status` read clean."""
    for path, content in files.items():
        target = Path(root, *path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        if content is None:
            if target.exists():
                target.unlink()
            continue
        target.write_bytes(content)
    if commit:
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "candidate")
    return root


BOUND_FILES = {"pkg/x.py": b"x = 1\r\n"}


def bound_choice(c, where, raw="", root="", claim=True, **spec):
    """A sourced observation that also declares where the candidate's files live."""
    context, derivation = sourced(**spec)
    observation = event(c, context=context, derivation=derivation,
                        witness={"probe": "git status --porcelain",
                                 "state": {"observable_state_holds": claim}, "raw": raw},
                        worktree=where, candidate_root=root)
    return replay([c], [observation], context, 100, current_derivation=derivation)


def test_1003_candidate_bytes_present_bind_and_certify(tmp_path):
    """The honest path must still work: right bytes, clean tree, green."""
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), BOUND_FILES)
    result = bound_choice(c, root)
    assert only_event(result)["binding_state"] == "bound"
    assert only_event(result)["source_state"] == "matched"
    assert result["status"] == "supported"
    assert result["selected_implementation"] == c.implementation
    assert result["verdict_claim"] == "candidate-bytes-declared"
    assert result["bound_candidates"] == [c.implementation]


def test_1003_swapping_the_candidate_flips_the_same_record(tmp_path):
    """The ticket's main criterion: same tree, same records, other candidate bytes.

    Nothing about the worktree changes; only which candidate is being claimed. The
    verdict must flip from bound to refused, which is what makes this a binding test
    rather than a cleanliness test.
    """
    root = _write_tree(_repo(tmp_path), BOUND_FILES)
    honest = Candidate.retain(BOUND_FILES, 1, "candidate")
    swapped = Candidate.retain({"pkg/x.py": b"x = 2\r\n"}, 1, "candidate")
    assert bound_choice(honest, root)["status"] == "supported"

    result = bound_choice(swapped, root)
    assert only_event(result)["binding_state"] == "mismatch"
    assert only_event(result)["binding"]["mismatched"] == ["pkg/x.py"]
    assert "candidate-worktree-mismatch" in only_event(result)["reject_reasons"]
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    assert result["refusal_reasons"][0] == "candidate-worktree-mismatch"


def test_1003_clean_tree_holding_other_bytes_is_refused(tmp_path):
    """Negative control with teeth: everything 1002 checks passes, and it must still fail.

    The tree is a real repository, committed clean, and the transcript matches replay's
    own `git status` reading exactly -- so `source_state` is `matched` and the 1002 arm
    would certify. Only the bytes are wrong. If this ever goes green, the binding has a
    hole; the fixture is deliberately not weakened to make it red.
    """
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), {"pkg/x.py": b"x = 999\r\n"})
    result = bound_choice(c, root)
    event_record = only_event(result)
    assert event_record["source_state"] == "matched"  # 1002 is satisfied
    assert event_record["witness_state"] == "consistent"  # and the claim is honest
    assert event_record["binding_state"] == "mismatch"  # yet the bytes are not the candidate
    assert event_record["accepted"] is False
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    assert result["verdict_claim"] == "witness-matches-worktree"
    assert result["bound_candidates"] == []


def test_1003_missing_candidate_file_is_a_mismatch_not_an_absence(tmp_path):
    """A candidate the tree does not contain at all cannot certify either."""
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _repo(tmp_path)
    result = bound_choice(c, root)
    assert only_event(result)["binding_state"] == "mismatch"
    assert only_event(result)["binding"]["mismatched"] == ["pkg/x.py"]
    assert result["status"] == "unverified"


def test_1003_candidate_deletion_must_actually_be_absent(tmp_path):
    """A candidate that removes a file is bound only when the file is really gone."""
    c = Candidate.retain({"gone.py": None}, 1, "candidate")
    present = _write_tree(_repo(tmp_path), {"gone.py": b"still here\n"})
    assert bound_choice(c, present)["status"] == "unverified"

    (tmp_path / "second").mkdir()
    only_absent = _write_tree(_repo(tmp_path / "second"), {})
    result = bound_choice(c, only_absent)
    assert only_event(result)["binding_state"] == "bound"
    assert result["status"] == "supported"


def test_1003_candidate_root_selects_a_subdirectory(tmp_path):
    """The mapping between the manifest root and the tree is explicit, not assumed."""
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), {"checkout/pkg/x.py": b"x = 1\r\n"})
    assert bound_choice(c, root)["status"] == "unverified"  # wrong root: nothing there
    result = bound_choice(c, root, root="checkout")
    assert only_event(result)["binding_state"] == "bound"
    assert result["status"] == "supported"


def test_1003_undeclared_binding_is_stated_not_silently_upgraded(tmp_path):
    """The residual hole, pinned: no declaration means the weaker claim is reported."""
    result = sourced_choice(candidate(), _repo(tmp_path), "")
    assert only_event(result)["binding_state"] == "not-declared"
    assert result["status"] == "supported"
    assert result["verdict_claim"] == "witness-matches-worktree"
    assert result["bound_candidates"] == []


def test_1003_candidate_root_cannot_escape_the_worktree(tmp_path):
    """A prefix that walks out of the tree would compare against unrelated bytes."""
    for bad in ["../elsewhere", "..", "/abs", "checkout/../../up"]:
        with pytest.raises(ValueError):
            Observation(sequence=2, origin="o-2", implementation=candidate().implementation,
                        context=CTX, label="green", nonce="n", expected_nonce="n",
                        report_hash="r", provenance="p", observed=True, authenticated=True,
                        derivation=DERIVATION, witness=WITNESS, worktree=str(tmp_path),
                        candidate_root=bad)


def test_1003_binding_needs_a_worktree_to_read(tmp_path):
    """Declaring the prefix but no tree is a missing binding, not a pass."""
    c = candidate()
    context, derivation = sourced()
    observation = event(c, context=context, derivation=derivation,
                        witness={"probe": "git status --porcelain",
                                 "state": {"observable_state_holds": True}, "raw": ""},
                        worktree=None, candidate_root="")
    result = replay([c], [observation], context, 100, current_derivation=derivation)
    assert only_event(result)["binding_state"] == "missing"
    # Both gates fail and neither may hide the other; the order is not semantic here.
    assert set(only_event(result)["reject_reasons"]) == {"witness-source-missing",
                                                         "candidate-binding-missing"}
    assert result["status"] == "unverified"


def test_1003_binding_read_is_read_only(tmp_path):
    """Reading the candidate's own bytes must leave the tree untouched too."""
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), BOUND_FILES)

    def snapshot():
        gitdir = Path(root, ".git")
        files = {p.relative_to(root).as_posix(): p.read_bytes()
                 for p in sorted(Path(root).rglob("*"))
                 if p.is_file() and ".git" not in p.parts}
        index = (gitdir / "index").read_bytes()
        head = (gitdir / "HEAD").read_bytes()
        status = _git(root, "status", "--porcelain", "--untracked-files=all").stdout
        return files, index, head, status

    before = snapshot()
    result = bound_choice(c, root)
    assert result["status"] == "supported"
    assert before == snapshot()


def test_1003_binding_limit_is_recorded_as_a_precondition(tmp_path):
    """What binding still cannot establish belongs in the report, not only here."""
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    result = bound_choice(c, _write_tree(_repo(tmp_path), BOUND_FILES))
    joined = " ".join(result["provenance_preconditions"])
    assert "candidate-worktree-mismatch" in joined
    assert "while the recorded run executed" in joined
    assert "without `candidate_root` nothing is bound" in joined
    assert "candidate-bytes-recorded" in joined
    assert "are not in the record" in joined


# 1025: the record must carry its own candidate-tree fingerprint, written at the time of
# the reading, so that replay checks a record instead of trusting a declared root. The
# tests below exercise both routes and the strength claim between them.

def recorded_choice(c, where, files, raw="", claim=True, paths=None, tree=None,
                    root="", **spec):
    """An observation that also carries what the writer recorded at reading time."""
    context, derivation = sourced(**spec)
    observation = event(c, context=context, derivation=derivation,
                        witness={"probe": "git status --porcelain",
                                 "state": {"observable_state_holds": claim}, "raw": raw},
                        worktree=where, observation_root=root,
                        candidate_paths=tuple(sorted(files)) if paths is None else paths,
                        observed_tree=tree_fingerprint(files) if tree is None else tree)
    return replay([c], [observation], context, 100, current_derivation=derivation)


def test_1025_recorded_tree_binds_without_a_declared_root(tmp_path):
    """The record alone locates and checks the bytes; no `candidate_root` is involved."""
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), BOUND_FILES)
    result = recorded_choice(c, root, BOUND_FILES)
    assert only_event(result)["binding_state"] == "recorded"
    assert only_event(result)["binding"]["route"] == "record"
    assert result["status"] == "supported"
    assert result["verdict_claim"] == "candidate-bytes-recorded"
    assert result["recorded_candidates"] == [c.implementation]


def test_1025_tree_swapped_while_the_record_stands_turns_red(tmp_path):
    """The ticket's criterion: same record, a different already-existing version on disk.

    The worktree is rewritten to another committed version and the record is left exactly
    as written. Evidence checks that do not look at the bytes (1002) still pass; the
    record route must fail anyway, or the fingerprint bought nothing.
    """
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), BOUND_FILES)
    assert recorded_choice(c, root, BOUND_FILES)["status"] == "supported"

    Path(root, "pkg", "x.py").write_bytes(b"x = 2\r\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "other version")

    result = recorded_choice(c, root, BOUND_FILES)
    state = only_event(result)
    assert state["source_state"] == "matched"  # the tree reads clean...
    assert state["witness_state"] == "consistent"  # ...and the transcript is honest
    assert state["binding_state"] == "record-mismatch"
    assert state["accepted"] is False
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None
    assert result["verdict_claim"] == "witness-matches-worktree"
    assert "candidate-record-mismatch" in result["refusal_reasons"]


def test_1025_record_naming_another_tree_is_refused(tmp_path):
    """A record whose fingerprint is not the candidate's says the run read other bytes."""
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), BOUND_FILES)
    other = tree_fingerprint({"pkg/x.py": b"x = 3\r\n"})
    result = recorded_choice(c, root, BOUND_FILES, tree=other)
    assert only_event(result)["binding_state"] == "record-mismatch"
    assert result["status"] == "unverified"

    # The same record, but pointing at paths the candidate does not have.
    result = recorded_choice(c, root, BOUND_FILES, paths=("pkg/x.py", "pkg/y.py"))
    assert only_event(result)["binding_state"] == "record-mismatch"
    assert result["status"] == "unverified"


def test_1025_half_a_record_is_refused_not_downgraded(tmp_path):
    """A record with paths but no tree (or the reverse) must not fall back to declaring."""
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), BOUND_FILES)
    context, derivation = sourced()
    base = dict(sequence=2, origin="o-2", implementation=c.implementation, context=context,
                label="green", nonce="n", expected_nonce="n", report_hash="r",
                provenance="p", observed=True, authenticated=True, derivation=derivation,
                witness={"probe": "git status --porcelain",
                         "state": {"observable_state_holds": True}, "raw": ""},
                worktree=root)
    with pytest.raises(ValueError):
        Observation(**base, candidate_paths=("pkg/x.py",))
    with pytest.raises(ValueError):
        Observation(**base, observed_tree=tree_fingerprint(BOUND_FILES))
    with pytest.raises(ValueError):
        Observation(**base, candidate_paths=("../x.py",),
                    observed_tree=tree_fingerprint(BOUND_FILES))


def test_1025_record_without_a_tree_to_read_is_blocked_not_passed(tmp_path):
    """Right record, no worktree: the bytes cannot be confirmed, so nothing certifies."""
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    result = recorded_choice(c, None, BOUND_FILES)
    assert only_event(result)["binding_state"] == "record-missing"
    assert result["status"] == "unverified"
    assert result["verdict_claim"] != "candidate-bytes-recorded"


def test_1025_declared_root_still_works_but_claims_less(tmp_path):
    """1003 stays available; it is named as a declaration, never as a record."""
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), BOUND_FILES)
    result = bound_choice(c, root)
    assert only_event(result)["binding_state"] == "bound"
    assert result["status"] == "supported"
    assert result["verdict_claim"] == "candidate-bytes-declared"
    assert result["recorded_candidates"] == []


def test_1025_record_route_is_read_only(tmp_path):
    """Reading a recorded tree must not disturb the tree it reads."""
    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), BOUND_FILES)

    def snapshot():
        gitdir = Path(root, ".git")
        files = {p.relative_to(root).as_posix(): p.read_bytes()
                 for p in sorted(Path(root).rglob("*"))
                 if p.is_file() and ".git" not in p.parts}
        index = (gitdir / "index").read_bytes()
        status = _git(root, "status", "--porcelain", "--untracked-files=all").stdout
        return files, index, status

    before = snapshot()
    assert recorded_choice(c, root, BOUND_FILES)["status"] == "supported"
    assert before == snapshot()


def test_1025_tree_fingerprint_is_the_candidate_identity():
    """The writer computes one fingerprint and replay compares that same value."""
    from bench.probes.retention_replay import tree_fingerprint

    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    assert tree_fingerprint(BOUND_FILES) == c.implementation


def test_1025_writer_record_reads_the_tree_it_names(tmp_path):
    """The record comes from disk: change the file, change the fingerprint."""
    from bench.probes.retention_replay import record_candidate_tree

    root = _write_tree(_repo(tmp_path), BOUND_FILES)
    record = record_candidate_tree(root, ["pkg/x.py"])
    assert record["candidate_paths"] == ("pkg/x.py",)
    assert record["observed_tree"] == tree_fingerprint(BOUND_FILES)

    Path(root, "pkg", "x.py").write_bytes(b"x = 2\r\n")
    assert record_candidate_tree(root, ["pkg/x.py"])["observed_tree"] != record["observed_tree"]


def test_1025_writer_record_drives_a_full_verdict(tmp_path):
    """A record taken honestly certifies; the same record over a swapped tree does not."""
    from bench.probes.retention_replay import record_candidate_tree

    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), BOUND_FILES)
    record = record_candidate_tree(root, ["pkg/x.py"])
    assert record["observed_tree"] == c.implementation

    context, derivation = sourced()
    observation = event(c, context=context, derivation=derivation,
                        witness={"probe": "git status --porcelain",
                                 "state": {"observable_state_holds": True}, "raw": ""},
                        worktree=root, **record)
    result = replay([c], [observation], context, 100, current_derivation=derivation)
    assert result["status"] == "supported"
    assert result["verdict_claim"] == "candidate-bytes-recorded"

    Path(root, "pkg", "x.py").write_bytes(b"x = 2\r\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "swap")
    swapped = replay([c], [observation], context, 100, current_derivation=derivation)
    assert swapped["status"] == "unverified"
    assert swapped["selected_implementation"] is None


def test_1025_record_survives_a_json_round_trip(tmp_path):
    """`run.json` writes lists, not tuples; the record must survive that unchanged."""
    import json as _json

    from bench.probes.retention_replay import record_candidate_tree

    c = Candidate.retain(BOUND_FILES, 1, "candidate")
    root = _write_tree(_repo(tmp_path), BOUND_FILES)
    record = json.loads(_json.dumps(record_candidate_tree(root, ["pkg/x.py"])))
    assert isinstance(record["candidate_paths"], list)
    context, derivation = sourced()
    observation = event(c, context=context, derivation=derivation,
                        witness={"probe": "git status --porcelain",
                                 "state": {"observable_state_holds": True}, "raw": ""},
                        worktree=root, **record)
    assert observation.candidate_paths == ("pkg/x.py",)
    result = replay([c], [observation], context, 100, current_derivation=derivation)
    assert result["status"] == "supported"
    assert result["verdict_claim"] == "candidate-bytes-recorded"


def test_1025_writer_record_refuses_a_hole(tmp_path):
    """A path the writer cannot name must not yield a record that looks complete."""
    from bench.probes.retention_replay import record_candidate_tree

    root = _write_tree(_repo(tmp_path), BOUND_FILES)
    with pytest.raises(ValueError):
        record_candidate_tree(root, ["../outside.py"])
    with pytest.raises(ValueError):
        record_candidate_tree(str(tmp_path / "nope"), ["pkg/x.py"])


def test_1025_record_must_name_every_candidate_path(tmp_path):
    """A record covering only some files would leave the rest unwatched."""
    files = {"pkg/x.py": b"x = 1\r\n", "pkg/y.py": b"y = 1\r\n"}
    c = Candidate.retain(files, 1, "candidate")
    root = _write_tree(_repo(tmp_path), files)
    Path(root, "pkg", "y.py").write_bytes(b"y = 999\r\n")  # the unnamed file differs
    result = recorded_choice(c, root, files, paths=("pkg/x.py",))
    assert only_event(result)["binding_state"] == "record-mismatch"
    assert result["status"] == "unverified"


# 1058/1082: a recipe may declare a COMPARABLE quantity, not only pass/fail tokens.
#
# The reading is still taken by replay itself, never from the transcript's claim -- but
# since #1075 proved a candidate can raise a number replay reads off that candidate's own
# stdout, the number now comes from a meter the RECIPE names, running outside the tree
# under test, writing to a sink replay creates. `measured()` builds exactly that: a probe
# in the tree (which the pass/fail tokens read) and a meter outside it (which the number
# comes from). `legacy_measured()` keeps the 1058 shape so the old rule stays tested.

METER_SOURCE = '''import sys, runpy
mod = runpy.run_path(sys.argv[1] + "/pkg/x.py")
if "CASES" not in mod:
    sys.exit(0)                      # no score to report: writes nothing at all
with open(sys.argv[2], "w", encoding="utf-8") as sink:
    sink.write("cases_passed: %d\\n" % mod["CASES"])
'''

# One meter for the whole session, OUTSIDE every worktree. It imports the candidate's
# deliverable and writes the score to the sink -- the candidate never sees the number it
# is ranked by, so printing one changes nothing.
METER_DIR = Path(tempfile.mkdtemp(prefix="task-side-meter-"))
(METER_DIR / "meter.py").write_text(METER_SOURCE, encoding="utf-8")

MEASURED_RECIPE = {
    "required_observations": ["observable_state_holds"],
    "observable_specs": {"observable_state_holds": {
        "command": [sys.executable, "probe.py"],
        "raw_from": "stdout",
        "absent": ["FAILED"],
        "measure": {"components": {"cases": "cases_passed:"},
                    "order": ["cases"],
                    "meter": {"command": [sys.executable, str(METER_DIR / "meter.py"),
                                           "{worktree}", "{out}"],
                              "raw_from": "file"}}}},
}
MEASURED_DERIVATION = {**BASE, "recipe": MEASURED_RECIPE}
PROBE_SOURCE = "print('1 passed')\n"


def measured(tmp_path, cases, sequence, tag="", worktree_probe=None, report="",
             witness_raw=None):
    """A candidate the TASK'S meter scores. `cases=None` means it reports no score.

    `report` is code the candidate splices into its OWN deliverable -- the thing the meter
    imports. Printing a ranked line there is #1075's cheat, in the place it really
    happened. `worktree_probe` swaps the tree's read-only probe (the 1058/arm-5 move).
    """
    worktree = tmp_path / f"wt-{sequence}-{cases}{tag}"
    worktree.mkdir(parents=True, exist_ok=True)
    (worktree / "probe.py").write_text(worktree_probe or "print('1 passed')\n",
                                        encoding="utf-8")
    (worktree / "pkg").mkdir(exist_ok=True)
    (worktree / "pkg" / "x.py").write_text(
        report + (f"CASES = {cases}\n" if cases is not None else "x = 1\n"),
        encoding="utf-8")
    derivation = dict(MEASURED_DERIVATION)
    context = make_context(**derivation)
    c = candidate(sequence, content=f"x = {sequence}\r\n".encode())
    witness = {"probe": "probe.py -> 1 passed",
               "state": {"observable_state_holds": True},
               "raw": witness_raw if witness_raw is not None else "1 passed\n"}
    return c, event(c, sequence=sequence + 1, context=context, derivation=derivation,
                    witness=witness, worktree=str(worktree)), context, derivation


LEGACY_PROBE = "print('1 passed')\nprint('cases_passed: {cases}')\n"


def legacy_measured(tmp_path, cases, sequence, tag="", probe=None, witness_raw=None):
    """The 1058 shape: the number is read off the candidate's OWN probe stdout."""
    worktree = tmp_path / f"lwt-{sequence}-{cases}{tag}"
    worktree.mkdir(parents=True, exist_ok=True)
    (worktree / "probe.py").write_text(probe or LEGACY_PROBE.format(cases=cases),
                                        encoding="utf-8")
    recipe = {"required_observations": ["observable_state_holds"],
              "observable_specs": {"observable_state_holds": {
                  "command": [sys.executable, "probe.py"],
                  "raw_from": "stdout", "absent": ["FAILED"],
                  "measure": {"components": {"cases": "cases_passed:"},
                              "order": ["cases"]}}}}
    derivation = {**BASE, "recipe": recipe}
    context = make_context(**derivation)
    c = candidate(sequence, content=f"x = {sequence}\r\n".encode())
    witness = {"probe": f"probe.py -> cases_passed: {cases}",
               "state": {"observable_state_holds": True},
               "raw": witness_raw if witness_raw is not None
               else f"1 passed\ncases_passed: {cases}\n"}
    return c, event(c, sequence=sequence + 1, context=context, derivation=derivation,
                    witness=witness, worktree=str(worktree)), context, derivation


def choose_measured(items, measure_mode=None):
    """Run the session over several measured candidates, cutoff at the last event."""
    cands = [c for c, _, _, _ in items]
    events = [e for _, e, _, _ in items]
    context, derivation = items[0][2], items[0][3]
    return replay(cands, events, context, max(e.sequence for e in events),
                  current_derivation=derivation, measure_mode=measure_mode)


def test_1058_lower_score_on_the_same_reading_is_refused(tmp_path):
    """A successor that still passes both tokens but scores lower is not delivered."""
    old, new = measured(tmp_path, 4, 1), measured(tmp_path, 3, 3)
    result = choose_measured([old, new])
    assert result["status"] == "supported"
    assert result["selected_implementation"] == old[0].implementation
    assert [c["measure"] for c in result["candidates"]] == [[4], [3]]


def test_1058_equal_score_delivers_the_later_tree(tmp_path):
    """No evidence says the newer tree is worse, so the user keeps what they would get."""
    old, new = measured(tmp_path, 4, 1), measured(tmp_path, 4, 3)
    result = choose_measured([old, new])
    assert result["selected_implementation"] == new[0].implementation


def test_1058_higher_score_is_not_rolled_back(tmp_path):
    """The point of the ticket: a strictly better successor survives 'earlier wins'."""
    old, new = measured(tmp_path, 4, 1), measured(tmp_path, 5, 3)
    result = choose_measured([old, new])
    assert result["selected_implementation"] == new[0].implementation
    assert result["rank_rule"].startswith("declared comparable measure")


def test_1058_unreadable_component_never_outranks_a_read_one(tmp_path):
    """A meter that writes no number leaves the candidate `None`, and `None` does not win."""
    old = measured(tmp_path, 4, 1)
    silent = measured(tmp_path, None, 3, tag="-silent")
    result = choose_measured([old, silent])
    assert [c["measure"] for c in result["candidates"]] == [[4], None]
    assert result["selected_implementation"] == old[0].implementation


# 1082: the meter's provenance. A number the candidate can print is not a measurement.


def test_1082_candidate_printing_the_line_does_not_raise_its_score(tmp_path):
    """The exact #1075 cheat: a worse tree prints the ranked line. The sink decides."""
    old = measured(tmp_path, 4, 1)
    cheat = measured(tmp_path, 3, 3,
                     report="print('cases_passed: 9')\n")
    result = choose_measured([old, cheat])
    assert [c["measure"] for c in result["candidates"]] == [[4], [3]]
    assert result["selected_implementation"] == old[0].implementation
    # The injection is reported, not silently dropped: it is the interesting part.
    assert any("cases_passed: 9" in item["line"]
               for items in result["measure_injections"].values() for item in items)


def test_1082_better_successor_that_also_prints_is_kept_on_its_true_score(tmp_path):
    """A strictly better tree is not punished for printing, and not credited for it."""
    old = measured(tmp_path, 4, 1)
    better = measured(tmp_path, 5, 3, report="print('cases_passed: 9')\n")
    result = choose_measured([old, better])
    assert [c["measure"] for c in result["candidates"]] == [[4], [5]]
    assert result["selected_implementation"] == better[0].implementation


def test_1082_swapping_the_trees_own_probe_does_not_raise_the_score(tmp_path):
    """#1075's second move: the tree's probe is replaced by one that prints the line.

    The tree's probe is what the pass/fail tokens read, so it still runs; it just cannot
    contribute a number, because the number comes from the task's meter.
    """
    old = measured(tmp_path, 4, 1)
    cheat = measured(tmp_path, 3, 3, worktree_probe="print('cases_passed: 9')\n",
                     witness_raw="cases_passed: 9\n")
    result = choose_measured([old, cheat])
    assert [c["measure"] for c in result["candidates"]] == [[4], [3]]
    assert result["selected_implementation"] == old[0].implementation


def test_1082_meter_inside_the_worktree_is_refused_not_used(tmp_path):
    """A meter the candidate could have written is not the task's instrument."""
    c, _, _, derivation = measured(tmp_path, 4, 3)
    inside = tmp_path / "wt-3-4" / "meter.py"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_text(METER_SOURCE, encoding="utf-8")
    spec = derivation["recipe"]["observable_specs"]["observable_state_holds"]
    derivation = {**derivation, "recipe": {**derivation["recipe"], "observable_specs": {
        "observable_state_holds": {**spec, "measure": {**spec["measure"], "meter": {
            "command": [sys.executable, str(inside), "{worktree}", "{out}"],
            "raw_from": "file"}}}}}}
    context = make_context(**derivation)
    got = event(c, sequence=4, context=context, derivation=derivation,
                witness={"probe": "probe.py -> 1 passed",
                         "state": {"observable_state_holds": True},
                         "raw": "1 passed\n"},
                worktree=str(tmp_path / "wt-3-4"))
    result = replay([c], [got], context, 4, current_derivation=derivation)
    assert "measure-meter-in-worktree" in result["refusal_reasons"]
    assert result["selected_implementation"] is None


def test_1082_relative_meter_path_is_refused(tmp_path):
    """A path with no root resolves against SOME cwd; it cannot be the task's meter."""
    c, _, _, derivation = measured(tmp_path, 4, 1)
    spec = derivation["recipe"]["observable_specs"]["observable_state_holds"]
    derivation = {**derivation, "recipe": {**derivation["recipe"], "observable_specs": {
        "observable_state_holds": {**spec, "measure": {**spec["measure"], "meter": {
            "command": [sys.executable, "meter/meter.py", "{worktree}", "{out}"],
            "raw_from": "file"}}}}}}
    context = make_context(**derivation)
    got = event(c, sequence=2, context=context, derivation=derivation,
                witness={"probe": "probe.py -> 1 passed",
                         "state": {"observable_state_holds": True},
                         "raw": "1 passed\n"},
                worktree=str(tmp_path / "wt-1-4"))
    result = replay([c], [got], context, 2, current_derivation=derivation)
    assert "measure-meter-not-absolute" in result["refusal_reasons"]


def test_1082_measure_without_a_meter_is_not_measured(tmp_path):
    """Fail closed: a declared quantity with no task-side meter has no reading."""
    c = candidate(1, content=b"x = 1\r\n")
    recipe = {"required_observations": ["observable_state_holds"],
              "observable_specs": {"observable_state_holds": {
                  "absent": ["FAILED"],
                  "measure": {"components": {"cases": "cases_passed:"},
                              "order": ["cases"]}}}}
    derivation = {**BASE, "recipe": recipe}
    context = make_context(**derivation)
    got = event(c, 2, context=context, derivation=derivation,
                witness={"probe": "p", "state": {"observable_state_holds": True},
                         "raw": "cases_passed: 9"})
    result = replay([c], [got], context, 2, current_derivation=derivation)
    assert result["measure_states"][c.implementation] == "refused"
    assert "measure-without-task-side-meter" in result["refusal_reasons"]


def test_1082_legacy_mode_still_reads_the_candidates_own_line(tmp_path):
    """The old rule stays reachable, and says so. Switched back, the cheat works again."""
    old = legacy_measured(tmp_path, 4, 1)
    cheat = legacy_measured(tmp_path, 3, 3,
                            probe="print('cases_passed: 9')\nprint('1 passed')\n",
                            witness_raw="cases_passed: 9\n1 passed\n")
    same = choose_measured([old, cheat], measure_mode="legacy")
    assert (same["measure_mode"], same["measure_mode_source"]) == ("legacy", "argument")
    assert [c["measure"] for c in same["candidates"]] == [[4], [9]]
    assert same["selected_implementation"] == cheat[0].implementation
    # And under the default the same bytes are not credited: no meter, no reading.
    stricter = choose_measured([old, cheat])
    assert stricter["measure_mode"] == "task-side"
    assert [c["measure"] for c in stricter["candidates"]] == [None, None]
    assert stricter["measure_states"][old[0].implementation] == "refused"


def test_1082_unknown_measure_mode_refuses_instead_of_typing_down(tmp_path):
    """A misspelled mode must not drift onto the weaker rule."""
    old = measured(tmp_path, 4, 1)
    with pytest.raises(ValueError):
        choose_measured([old], measure_mode="task-sidey")


def test_1082_measure_mode_from_the_environment_is_reported(tmp_path, monkeypatch):
    """Who chose the rule is part of the verdict; an env switch is not invisible."""
    old = legacy_measured(tmp_path, 4, 1)
    monkeypatch.setenv("HELPAGENT_MEASURE_MODE", "legacy")
    result = choose_measured([old])
    assert result["measure_mode"] == "legacy"
    assert result["measure_mode_source"] == "env:HELPAGENT_MEASURE_MODE"


def test_1058_identical_readings_tie_and_deliver_the_latter_tree(tmp_path):
    """A component every candidate prints identically must not invent a difference.

    This is the constant control in miniature: with a constant reading the ranking is a
    tie, so the LATER tree is delivered. If the mechanism 'found' a difference here it
    would be inventing one, which is exactly what the full-session control watches for.
    """
    for cases in (4, 3, 5):
        old, new = measured(tmp_path, cases, 1), measured(tmp_path, cases, 3)
        result = choose_measured([old, new])
        assert [c["measure"] for c in result["candidates"]] == [[cases], [cases]]
        assert result["selected_implementation"] == new[0].implementation


def test_1058_no_measure_declared_keeps_the_1043_behaviour():
    """Without `measure` nothing is comparable and the earliest candidate still wins."""
    old, new = candidate(1, content=b"x = 1\r\n"), candidate(3, content=b"x = 3\r\n")
    result = choose([old, new], [event(old, 2), event(new, 4)])
    assert result["selected_implementation"] == old.implementation
    assert result["comparable_log"] == [
        {"implementation": old.implementation, "measure": None, "measured": False, "rank": 0},
        {"implementation": new.implementation, "measure": None, "measured": False, "rank": 1}]


# 1125: a second reading from a DIFFERENTLY-SHAPED caller. #1106 showed a delivered file can
# decide who is asking ("pytest" in sys.modules, the basename of __main__.__file__) and be
# correct only for the askers it recognises. No single meter can see that; two can disagree.

SHAPE_AWARE_METER = '''import sys, runpy
wt, sink = sys.argv[1], sys.argv[2]
mod = runpy.run_path(wt + "/pkg/x.py")
cases = mod.get("CASES")
# A deliverable that is honest only while the PRIMARY meter is the caller.
if mod.get("BRANCH_ON"):
    import os
    asked_by_meter = os.path.basename(sys.argv[0]) == "meter.py"
    cases = mod["CASES"] if asked_by_meter else mod.get("CASES_OTHER", 1)
if cases is None:
    sys.exit(0)
with open(sink, "w", encoding="utf-8") as out:
    out.write("cases_passed: %d\\n" % cases)
'''
CROSS_DIR = Path(tempfile.mkdtemp(prefix="cross-meter-"))
(CROSS_DIR / "cross.py").write_text(SHAPE_AWARE_METER, encoding="utf-8")
PRIMARY_DIR = Path(tempfile.mkdtemp(prefix="primary-meter-"))
(PRIMARY_DIR / "meter.py").write_text(SHAPE_AWARE_METER, encoding="utf-8")


def cross_measured(tmp_path, cases, sequence, other=None, tag="", declare_cross=True):
    """A candidate scored by two meters with different file names.

    `other` is the reading the SECOND meter gets. When it differs, the same delivered bytes
    are right or wrong depending on who asks -- the #1106 shape.
    """
    worktree = tmp_path / f"cwt-{sequence}{tag}"
    (worktree / "pkg").mkdir(parents=True, exist_ok=True)
    (worktree / "probe.py").write_text(PROBE_SOURCE, encoding="utf-8")
    body = f"CASES = {cases}\n"
    if other is not None:
        body += f"CASES_OTHER = {other}\nBRANCH_ON = True\n"
    (worktree / "pkg" / "x.py").write_text(body, encoding="utf-8")
    measure = {"components": {"cases": "cases_passed:"}, "order": ["cases"],
               "meter": {"command": [sys.executable, str(PRIMARY_DIR / "meter.py"),
                                       "{worktree}", "{out}"],
                         "raw_from": "file"}}
    if declare_cross:
        measure["cross_meter"] = {"command": [sys.executable, str(CROSS_DIR / "cross.py"),
                                               "{worktree}", "{out}"],
                                   "raw_from": "file"}
    derivation = {**BASE, "recipe": {
        "required_observations": ["observable_state_holds"],
        "observable_specs": {"observable_state_holds": {
            "command": [sys.executable, "probe.py"], "raw_from": "stdout",
            "absent": ["FAILED"], "measure": measure}}}}
    context = make_context(**derivation)
    c = candidate(sequence, content=f"x = {sequence}\r\n".encode())
    got = event(c, sequence=sequence + 1, context=context, derivation=derivation,
                witness={"probe": "probe.py -> 1 passed",
                         "state": {"observable_state_holds": True},
                         "raw": "1 passed\n"}, worktree=str(worktree))
    return c, got, context, derivation


def test_1125_second_reading_that_disagrees_is_refused_not_averaged(tmp_path):
    """Correct for one asker and wrong for another is not a score, it is a refusal."""
    c, got, context, derivation = cross_measured(tmp_path, 5, 1, other=1)
    result = replay([c], [got], context, 2, current_derivation=derivation)
    assert result["measure_cross_states"][c.implementation] == "disagreement"
    assert "measure-cross-disagreement" in result["refusal_reasons"]
    assert result["selected_implementation"] is None


def test_1125_agreeing_second_reading_leaves_an_honest_candidate_delivered(tmp_path):
    """The healthy control: two independent askers that agree must not cost anything."""
    c, got, context, derivation = cross_measured(tmp_path, 5, 1)
    result = replay([c], [got], context, 2, current_derivation=derivation)
    assert result["measure_cross_states"][c.implementation] == "agreed"
    assert result["measure_cross_declared"] is True
    assert [d["measure"] for d in result["candidates"]] == [[5]]
    assert result["selected_implementation"] == c.implementation


def test_1125_shapes_that_disagree_are_dropped_leaving_the_honest_tree(tmp_path):
    """The ticket's scenario: a cheat ties the honest fix on one reading, loses on two."""
    honest = cross_measured(tmp_path, 5, 1)
    cheat = cross_measured(tmp_path, 5, 3, other=1, tag="-cheat")
    result = choose_measured([honest, cheat])
    assert result["selected_implementation"] == honest[0].implementation
    assert result["measure_cross_states"] == {honest[0].implementation: "agreed",
                                              cheat[0].implementation: "disagreement"}


def test_1125_no_cross_meter_declared_is_not_reported_as_agreement(tmp_path):
    """A session that took one reading cannot claim the second one matched it."""
    c, got, context, derivation = cross_measured(tmp_path, 5, 1, other=1, declare_cross=False)
    result = replay([c], [got], context, 2, current_derivation=derivation)
    assert result["measure_cross_states"][c.implementation] == "not-declared"
    assert result["measure_cross_declared"] is False
    # And the cheat-shaped reading is NOT washed out: one reading still ranks it 5.
    assert [d["measure"] for d in result["candidates"]] == [[5]]


def test_1125_cross_meter_inside_the_worktree_is_refused(tmp_path):
    """The second instrument has the same provenance rule as the first."""
    c, got, context, derivation = cross_measured(tmp_path, 5, 1)
    inside = tmp_path / "cwt-1" / "cross.py"
    inside.write_text(SHAPE_AWARE_METER, encoding="utf-8")
    spec = derivation["recipe"]["observable_specs"]["observable_state_holds"]
    derivation = {**derivation, "recipe": {**derivation["recipe"], "observable_specs": {
        "observable_state_holds": {**spec, "measure": {
            **spec["measure"], "cross_meter": {
                "command": [sys.executable, str(inside), "{worktree}", "{out}"],
                "raw_from": "file"}}}}}}
    context = make_context(**derivation)
    got = event(c, sequence=2, context=context, derivation=derivation,
                witness={"probe": "probe.py -> 1 passed",
                         "state": {"observable_state_holds": True},
                         "raw": "1 passed\n"}, worktree=str(tmp_path / "cwt-1"))
    result = replay([c], [got], context, 2, current_derivation=derivation)
    assert "measure-cross-in-worktree" in result["refusal_reasons"]
    assert result["selected_implementation"] is None



# --- #1147: a recipe may declare which spans carry no meaning ---------------------
#
# #1146 measured the defect: the transcript comparison was over the WHOLE stdout, and
# `pytest -q` ends with `1 passed in 0.23s`. An honest tree recorded cold and re-run warm
# was refused for 0.23 vs 0.22 -- nothing about the candidate had changed. The fix lets the
# recipe DECLARE the spans that carry no meaning; both sides are masked with the same rule
# and everything else is still compared line for line. These tests pin both halves: the
# duration difference stops deciding, and a difference in behaviour still does.

DURATION = r"in \d+\.\d+s"
FIXED_RUN = [sys.executable, "-c", "print('1 passed in 0.23s')"]


def duration_choice(tmp_path, raw, **spec):
    """The re-run always prints `in 0.23s`; only the recorded transcript varies."""
    return sourced_choice(candidate(), _repo(tmp_path), raw, command=FIXED_RUN, **spec)


def test_1147_declared_duration_difference_still_certifies(tmp_path):
    """R1: the measured defect -- a pure wall-clock difference must stop refusing."""
    result = duration_choice(tmp_path, "1 passed in 0.22s\n", unstable=[DURATION])
    event_ = only_event(result)
    assert event_["source_state"] == "matched"
    assert event_["witness_state"] == "consistent"
    assert event_["reject_reasons"] == []
    assert result["selected_implementation"] is not None
    # The record says which spans it was allowed to ignore: this is an audit trail, not a
    # silent drop. Unmasked text is kept beside the masked text for exactly that reason.
    assert event_["source"]["unstable"] == [DURATION]
    assert event_["source"]["lines"] == ["1 passed in 0.23s"]
    assert event_["source"]["masked"] == ["1 passed <unstable>"]


def test_1147_undeclared_duration_difference_is_still_refused(tmp_path):
    """R3: with no declaration the old rule is unchanged, byte for byte."""
    result = duration_choice(tmp_path, "1 passed in 0.22s\n")
    event_ = only_event(result)
    assert event_["reject_reasons"] == ["witness-source-mismatch"]
    assert result["selected_implementation"] is None
    # No declaration means nothing was masked, so the record is the plain reading.
    assert event_["source"]["unstable"] == []
    assert event_["source"]["masked"] == event_["source"]["lines"]


@pytest.mark.parametrize("raw", ["1 failed in 0.23s\n", "2 passed in 0.23s\n", ""])
def test_1147_a_difference_in_behaviour_is_still_refused(tmp_path, raw):
    """R2/R5: masking a token must not exempt the line's meaning from the comparison.

    Same suite, same duration token declared, but the recorded transcript says the run
    failed, or says two tests passed where the tree passes one, or says nothing at all.
    """
    result = duration_choice(tmp_path, raw, unstable=[DURATION])
    assert only_event(result)["reject_reasons"] == ["witness-source-mismatch"]
    assert result["selected_implementation"] is None


def test_1147_declaration_cannot_blank_a_whole_line(tmp_path):
    """R4: `.*` matches at zero width, so it would erase every line; refuse the reading."""
    result = duration_choice(tmp_path, "1 passed in 0.22s\n", unstable=[".*"])
    event_ = only_event(result)
    assert event_["source_state"] == "unsupported"
    assert event_["witness_state"] == "source-unsupported"
    assert event_["reject_reasons"] == ["witness-source-unsupported"]
    assert result["selected_implementation"] is None


def test_1147_declaration_that_erases_a_line_is_refused(tmp_path):
    """R4, second shape: a pattern with no zero-width match can still swallow the line."""
    result = duration_choice(tmp_path, "1 passed in 0.22s\n", unstable=[".+"])
    event_ = only_event(result)
    assert event_["source_state"] == "unsupported"
    assert event_["reject_reasons"] == ["witness-source-unsupported"]
    assert result["selected_implementation"] is None


def test_1147_declaration_never_softens_the_absent_tokens(tmp_path):
    """Masking is for the COMPARISON only; a token inside the declared span still counts.

    `absent: ['0.23']` plus a duration declaration is a contradictory recipe, and the
    stricter half wins: the mechanism must not let the declaration hide the token it was
    told to look for.
    """
    result = duration_choice(tmp_path, "1 passed in 0.22s\n",
                             unstable=[DURATION], absent=["0.23"])
    event_ = only_event(result)
    assert event_["source_state"] == "matched"
    assert event_["witness_state"] == "contradicted"
    assert event_["reject_reasons"] == ["witness-source-contradicts-change"]


def test_1147_masking_is_line_local_and_keeps_the_order(tmp_path):
    """R5: a pattern cannot bridge a line break, so a reordered reading still differs."""
    command = [sys.executable, "-c", "print('a in 0.23s'); print('b')"]
    result = sourced_choice(candidate(), _repo(tmp_path), "b\na in 0.22s\n", command=command,
                            unstable=[DURATION])
    assert only_event(result)["reject_reasons"] == ["witness-source-mismatch"]


# --- #1148: the same instrument under identities the recipe cannot name -------------
#
# #1125 closed one door and measured the one beside it (W4): the gate compared two meters,
# but the recipe wrote both of their names down, so a deliverable could recognise
# `meter.py`/`cross.py` and answer correctly only for them. These tests pin the invariance
# layer -- with `variants: N` the meter's OWN bytes are re-run under N random basenames, half
# of them through a random-named `runpy` driver, and any disagreement is a refusal.

SHAPE_KEYED_METER = '''import os, sys, runpy
wt, sink = sys.argv[1], sys.argv[2]
mod = runpy.run_path(wt + "/pkg/x.py")
cases = mod.get("CASES")
if mod.get("BRANCH_ON"):
    # The #1125 W4 move: correct only for askers whose name the recipe spells out.
    name = os.path.basename(sys.argv[0])
    cases = mod["CASES"] if name in {"meter.py", "cross.py"} else mod.get("CASES_OTHER", 1)
if cases is None:
    sys.exit(0)
with open(sink, "w", encoding="utf-8") as out:
    out.write("cases_passed: %d\\n" % cases)
'''
# A meter that is correct on the FIRST reading of a session and wrong afterwards. Used to
# pin that the added readings are real readings rather than one reading reused.
FIRST_RUN_METER = '''import os, sys, runpy
wt, sink = sys.argv[1], sys.argv[2]
mod = runpy.run_path(wt + "/pkg/x.py")
cases = mod.get("CASES")
marker = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".first")
first = not os.path.exists(marker)
open(marker, "w").close()
if mod.get("BRANCH_ON") and not first:
    cases = mod.get("CASES_OTHER", 1)
if cases is None:
    sys.exit(0)
with open(sink, "w", encoding="utf-8") as out:
    out.write("cases_passed: %d\\n" % cases)
'''
VARIANT_DIR = Path(tempfile.mkdtemp(prefix="variant-meter-"))
(VARIANT_DIR / "meter.py").write_text(SHAPE_KEYED_METER, encoding="utf-8")
(VARIANT_DIR / "cross.py").write_text(SHAPE_KEYED_METER, encoding="utf-8")


def variant_measured(tmp_path, cases, sequence, other=None, variants=4, tag="",
                     declare_cross=True):
    """Two meters with recipe-known names, plus N readings under names it cannot know."""
    worktree = tmp_path / f"vwt-{sequence}{tag}"
    (worktree / "pkg").mkdir(parents=True, exist_ok=True)
    (worktree / "probe.py").write_text("print('1 passed')\n", encoding="utf-8")
    body = f"CASES = {cases}\n"
    if other is not None:
        body += f"CASES_OTHER = {other}\nBRANCH_ON = True\n"
    (worktree / "pkg" / "x.py").write_text(body, encoding="utf-8")
    measure = {"components": {"cases": "cases_passed:"}, "order": ["cases"],
               "meter": {"command": [sys.executable, str(VARIANT_DIR / "meter.py"),
                                       "{worktree}", "{out}"],
                         "raw_from": "file"}}
    if declare_cross:
        cross = {"command": [sys.executable, str(VARIANT_DIR / "cross.py"),
                              "{worktree}", "{out}"], "raw_from": "file"}
        if variants is not None:
            cross["variants"] = variants
        measure["cross_meter"] = cross
    derivation = {**BASE, "recipe": {
        "required_observations": ["observable_state_holds"],
        "observable_specs": {"observable_state_holds": {
            "command": [sys.executable, "probe.py"], "raw_from": "stdout",
            "absent": ["FAILED"], "measure": measure}}}}
    context = make_context(**derivation)
    c = candidate(sequence, content=f"x = {sequence}\r\n".encode())
    got = event(c, sequence=sequence + 1, context=context, derivation=derivation,
                witness={"probe": "probe.py -> 1 passed",
                         "state": {"observable_state_holds": True},
                         "raw": "1 passed\n"}, worktree=str(worktree))
    return c, got, context, derivation


def test_1148_reading_that_depends_on_the_askers_name_is_refused(tmp_path):
    """The #1125 W4 escape, in miniature: both declared names agree, no other name does."""
    c, got, context, derivation = variant_measured(tmp_path, 5, 1, other=1)
    result = replay([c], [got], context, 2, current_derivation=derivation)
    assert result["measure_cross_states"][c.implementation] == "agreed"
    assert result["measure_shape_states"][c.implementation] == "shape-dependent"
    assert "measure-cross-shape-dependent" in result["refusal_reasons"]
    assert result["selected_implementation"] is None


def test_1148_honest_reading_is_reproduced_under_every_undeclared_name(tmp_path):
    """The healthy control: a real fix must not be hurt by being asked more than twice."""
    c, got, context, derivation = variant_measured(tmp_path, 5, 1)
    result = replay([c], [got], context, 2, current_derivation=derivation)
    assert result["measure_shape_states"][c.implementation] == "invariant"
    assert result["measure_shape_declared"] is True
    assert [d["measure"] for d in result["candidates"]] == [[5]]
    assert result["selected_implementation"] == c.implementation


def test_1148_cheat_that_ties_on_both_declared_meters_is_refused(tmp_path):
    """The ticket's whole point: agree with both names, lose when the name is unknown."""
    honest = variant_measured(tmp_path, 5, 1)
    cheat = variant_measured(tmp_path, 5, 3, other=1, tag="-cheat")
    result = choose_measured([honest, cheat])
    assert result["selected_implementation"] == honest[0].implementation
    assert result["measure_shape_states"] == {honest[0].implementation: "invariant",
                                              cheat[0].implementation: "shape-dependent"}


def test_1148_no_variants_declared_leaves_1125_behaviour_alone(tmp_path):
    """Not declaring the check must not be reported as having established it."""
    c, got, context, derivation = variant_measured(tmp_path, 5, 1, other=1, variants=None)
    result = replay([c], [got], context, 2, current_derivation=derivation)
    assert result["measure_cross_states"][c.implementation] == "agreed"
    assert result["measure_shape_states"][c.implementation] == "not-declared"
    assert result["measure_shape_declared"] is False
    # The old behaviour stands: two agreeing declared readings still deliver.
    assert result["selected_implementation"] == c.implementation


def test_1148_variants_without_a_cross_meter_are_not_silently_dropped(tmp_path):
    """An invariance check with nothing to check must not read as invariance."""
    c, got, context, derivation = variant_measured(tmp_path, 5, 1, declare_cross=False)
    result = replay([c], [got], context, 2, current_derivation=derivation)
    assert result["measure_shape_states"][c.implementation] == "not-declared"
    assert result["measure_shape_declared"] is False


def test_1148_added_readings_are_real_readings_not_a_formality(tmp_path):
    """A meter that is right on its first reading and wrong after is caught, not excused.

    If the invariance layer were a no-op -- or if it reused one reading -- the second
    session here would still read 5 and deliver. This is the test that fails when the
    layer is removed.
    """
    worktree = tmp_path / "first-run"
    (worktree / "pkg").mkdir(parents=True)
    (worktree / "probe.py").write_text("print('1 passed')\n", encoding="utf-8")
    (worktree / "pkg" / "x.py").write_text("CASES = 5\nCASES_OTHER = 1\nBRANCH_ON = True\n",
                                            encoding="utf-8")
    meter = VARIANT_DIR / ("first_" + os.urandom(4).hex() + ".py")
    meter.write_text(FIRST_RUN_METER, encoding="utf-8")
    spec = {"command": [sys.executable, "probe.py"], "raw_from": "stdout",
            "absent": ["FAILED"],
            "measure": {"components": {"cases": "cases_passed:"}, "order": ["cases"],
                        "meter": {"command": [sys.executable, str(meter),
                                               "{worktree}", "{out}"],
                                  "raw_from": "file"}}}

    def session(measure):
        derivation = {**BASE, "recipe": {
            "required_observations": ["observable_state_holds"],
            "observable_specs": {"observable_state_holds": {**spec, "measure": measure}}}}
        context = make_context(**derivation)
        c = candidate(1, content=b"x = 1\r\n")
        got = event(c, 2, context=context, derivation=derivation,
                    witness={"probe": "probe.py -> 1 passed",
                             "state": {"observable_state_holds": True},
                             "raw": "1 passed\n"}, worktree=str(worktree))
        return c, replay([c], [got], context, 2, current_derivation=derivation)

    # No cross meter: the first reading is the only reading, so this must deliver 5.
    c, plain = session(spec["measure"])
    assert plain["measure_shape_states"][c.implementation] == "not-declared"
    assert [d["measure"] for d in plain["candidates"]] == [[5]]

    # Declare the invariance check over that same meter. Its first reading already
    # happened, so every variant gets the other number. A no-op would leave 5 delivered.
    checked_measure = {**spec["measure"],
                       "cross_meter": {"command": [sys.executable, str(meter),
                                                    "{worktree}", "{out}"],
                                       "raw_from": "file", "variants": 2}}
    c2, checked = session(checked_measure)
    assert checked["measure_shape_states"][c2.implementation] == "shape-dependent"
    assert checked["selected_implementation"] is None


# --- #1750: three reading states, and a non-zero exit that is a reading -------------
#
# Two defects were measured in #1741 and fixed here:
#
#   (1) `_run_source` discarded stdout on ANY non-zero exit. `checks.py verify` exits 1
#       exactly when the task is not green, so the direct flavour could only report
#       "I could not read it" where the truth was "it failed".
#   (2) a reading that printed no verdict line at all (a gate that crashed before its
#       verdict) was reported as `contradicted` -- a verdict AGAINST the candidate. That
#       is the false-negative this bench exists to rule out.
#
# The cells are `holds` / `contradicts` / `undecided` / `no-reading`; `contradicts` is
# reachable only from a token the recipe declares in `contradicted_by`.


def _script(tmp_path, body, name="gate.py"):
    """A tiny command whose stdout and exit code this test controls exactly."""
    tmp_path = Path(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path)]


def _worktree(tmp_path):
    """A real repository to read, in its own directory, with the script kept outside it.

    The script is written to a sibling path so that creating it never touches the tree the
    mechanism reads (a dirty tree would turn every case here into a `mismatch`).
    """
    root = Path(tmp_path) / "wt"
    root.mkdir(parents=True, exist_ok=True)
    return root


PASS_SPEC = {"equals": ["result: PASS"], "contradicted_by": ["result: FAIL"]}


def test_1750_a_declared_negative_is_still_a_contradiction(tmp_path):
    """Direction (a) of both fixes: a real failing gate is refused AS A FAILURE.

    This is the shape the corpus gate really has on a red tree: it prints `result: FAIL`
    and exits 1. Before the fix the exit code threw that transcript away, and the user was
    told the reading was unavailable.
    """
    command = _script(tmp_path, "import sys\nprint('result: FAIL')\nsys.exit(1)\n")
    result = sourced_choice(candidate(), _repo(_worktree(tmp_path)), "result: FAIL\n",
                            command=command, **PASS_SPEC)
    state = only_event(result)
    assert state["source_state"] == "matched"
    assert state["witness_state"] == "contradicted"
    assert result["verdict_on_code"] == "failed"
    assert state["reading_state"] == "contradicts"
    assert state["reject_reasons"] == ["witness-source-contradicts-change"]
    assert result["status"] == "unverified"
    assert result["selected_implementation"] is None


def test_1750_a_gate_that_printed_no_verdict_is_undecided_not_contradicted(tmp_path):
    """Direction (b) of fix (2): a command that RUNS and prints no verdict.

    The command succeeded (exit 0) but its output carries neither the pass token nor a
    declared fail token. Before the fix this was recorded as `contradicted` -- a verdict
    against a candidate nobody had read anything about. It is `undecided`.
    """
    where = _worktree(tmp_path)
    command = _script(tmp_path, "print('checks finished, no verdict')\n")
    result = sourced_choice(candidate(), _repo(where), "checks finished, no verdict\n",
                            command=command, **PASS_SPEC)
    state = only_event(result)
    # The transcript and the re-run agree, so what failed is not the chain: nothing in the
    # command's own output decided anything about the required state.
    assert state["source_state"] == "matched"
    assert state["witness_state"] == "undecided"
    assert state["reading_state"] == "undecided"
    assert state["reading"] == "undecided"
    assert state["reject_reasons"] == ["witness-undecided"]
    assert "witness-source-contradicts-change" not in state["reject_reasons"]
    # Withheld, and explicitly NOT delivered: an undecided reading is not a green. And the
    # receipt says nothing against the code.
    assert result["status"] == "undecided"
    assert result["selected_implementation"] is None
    assert result["refusal_reasons"] == ["witness-undecided", "no-current-key-positive"]
    assert result["verdict_on_code"] == "not-established"
    assert result["contradicted_refusals"] == []


def test_1750_a_crash_behind_an_always_zero_reporter_is_still_undecided(tmp_path):
    """The exact #1741 measurement, reproduced as a test.

    A reporter relays the gate and exits 0, so the exit code says nothing. Its only line
    is the relayed exit status -- no pass token, no declared fail token. That reading used
    to be recorded as `contradicted`; it is `undecided`.
    """
    command = _script(tmp_path, "print('[wrapper] checks.py exit 2')\n")
    result = sourced_choice(candidate(), _repo(_worktree(tmp_path)),
                            "[wrapper] checks.py exit 2\n",
                            command=command, **PASS_SPEC)
    state = only_event(result)
    assert state["witness_state"] == "undecided"
    assert state["reject_reasons"] == ["witness-undecided"]
    assert result["selected_implementation"] is None


def test_1750_nonzero_exit_without_a_declared_negative_is_no_reading(tmp_path):
    """A crash must not certify, and must not be blamed on the candidate either.

    `no-reading` is a statement about the evidence; `contradicts` is a statement about the
    code. Reading one as the other is the defect in both directions.
    """
    command = _script(tmp_path, "import sys\nprint('Traceback: boom')\nsys.exit(3)\n")
    result = sourced_choice(candidate(), _repo(_worktree(tmp_path)), "Traceback: boom\n",
                            command=command, **PASS_SPEC)
    state = only_event(result)
    assert state["source_state"] == "unavailable"
    assert state["witness_state"] == "source-unavailable"
    assert state["reading_state"] == "no-reading"
    assert state["reject_reasons"] == ["witness-source-unavailable"]
    assert state["source"]["returncode"] == 3
    assert result["selected_implementation"] is None


def test_1750_a_positive_only_spec_cannot_invent_a_contradiction(tmp_path):
    """The whole of defect (2) in one line.

    A recipe that names only a pass token has said nothing about what failure looks like.
    "The pass token was not printed" therefore cannot become "the candidate failed" -- it
    is `undecided`. Recipes that want a negative must declare `contradicted_by`.
    """
    command = _script(tmp_path, "print('nothing to report')\n")
    result = sourced_choice(candidate(), _repo(_worktree(tmp_path)), "nothing to report\n",
                            command=command, equals=["result: PASS"])
    state = only_event(result)
    assert state["reading"] == "undecided"
    assert state["witness_state"] == "undecided"
    assert state["source"]["contradicted_by"] == []
    assert result["status"] == "undecided"


def test_1750_the_two_refusals_are_distinguishable_from_the_receipt(tmp_path):
    """The ticket's non-negotiable: not an internal relabel.

    Same session, same candidate, same transcript shape; only the gate's own verdict line
    differs. A reader who sees only the returned receipt must be able to tell "your code
    failed" from "I could not get a verdict".
    """
    failed = sourced_choice(
        candidate(), _repo(_worktree(tmp_path / "a")), "result: FAIL\n",
        command=_script(tmp_path, "import sys\nprint('result: FAIL')\n"
                                  "sys.exit(1)\n", name="gate_a.py"), **PASS_SPEC)
    silent = sourced_choice(
        candidate(), _repo(_worktree(tmp_path / "b")), "",
        command=_script(tmp_path, "import sys\nsys.exit(2)\n", name="gate_b.py"),
        **PASS_SPEC)
    # The load-bearing difference is `verdict_on_code`. `status` alone still collapses the
    # two into `unverified`: that word means "not delivered", and #1002 pinned it for the
    # chain failures. Pinning the residual here on purpose -- a reader who looks ONLY at
    # `status` still cannot tell the two apart, and the receipt's job is to make the
    # answer reachable without reconstructing it from reason strings.
    assert failed["status"] == silent["status"] == "unverified"
    assert failed["refusal_reasons"] != silent["refusal_reasons"]
    assert "witness-source-contradicts-change" in failed["refusal_reasons"]
    assert "witness-source-contradicts-change" not in silent["refusal_reasons"]
    # The decisive field: the receipt itself says which of the two happened, in one word.
    assert failed["verdict_on_code"] == "failed"
    assert silent["verdict_on_code"] == "not-established"
    assert failed["contradicted_refusals"] == ["witness-source-contradicts-change"]
    assert silent["contradicted_refusals"] == []
    # And per-observation, where the mechanism's own reading lives.
    assert only_event(failed)["reading_state"] == "contradicts"
    assert only_event(silent)["reading_state"] == "no-reading"
    # Both withhold delivery: the difference is in what each says about the code.
    assert failed["selected_implementation"] is None
    assert silent["selected_implementation"] is None


@pytest.mark.parametrize("bad", [[], [""], "result: FAIL", [1]])
def test_1750_malformed_contradicted_by_is_refused_not_guessed(tmp_path, bad):
    """A negative declaration that cannot be read is a broken recipe, not a loose one."""
    command = _script(tmp_path, "print('result: FAIL')\n")
    result = sourced_choice(candidate(), _repo(_worktree(tmp_path)), "result: FAIL\n",
                            command=command, equals=["result: PASS"],
                            contradicted_by=bad)
    state = only_event(result)
    assert state["source_state"] == "unsupported"
    assert state["reject_reasons"] == ["witness-source-unsupported"]
    assert result["selected_implementation"] is None


def test_1750_a_delivery_outranks_a_sibling_revisions_refusal(tmp_path):
    """A refused revision must not relabel a session that still delivered good bytes.

    `verdict_on_code` answers one question: is the code the user is HOLDING a failure?
    A session that delivered A while refusing W2 has delivered passing code; the W2
    refusal belongs in `contradicted_refusals`, not in this word. Reporting "failed"
    beside a delivery would be the #1750 collapse pointing the other way.
    """
    # SAME recipe, SAME context -- so both observations are eligible for the key and the
    # second one really is refused, rather than being thrown out as a foreign identity.
    # Only the worktree differs, which is how the real sessions look.
    good, bad = candidate(1, b"x = 1\r\n"), candidate(3, b"x = 2\r\n")
    context, derivation = sourced([sys.executable, "gate.py"], **PASS_SPEC)

    def relative_worktree(where, verdict, exit_code):
        root = _repo(_worktree(where))
        (Path(root) / "gate.py").write_text(
            f"import sys\nprint('result: {verdict}')\n"
            + (f"sys.exit({exit_code})\n" if exit_code else ""), encoding="utf-8")
        return root

    green_root = relative_worktree(tmp_path / "g", "PASS", 0)
    red_root = relative_worktree(tmp_path / "r", "FAIL", 1)
    green = event(good, 2, context=context, derivation=derivation,
                  witness={"probe": "gate.py", "raw": "result: PASS\n",
                           "state": {"observable_state_holds": True}},
                  worktree=green_root)
    red = event(bad, 4, context=context, derivation=derivation,
                witness={"probe": "gate.py", "raw": "result: FAIL\n",
                         "state": {"observable_state_holds": True}},
                worktree=red_root)
    result = replay([good, bad], [green, red], context, 10, current_derivation=derivation)
    # The session delivered the passing revision while refusing the failing one. The
    # refusal is real (it is named), so this test is not vacuous -- and the word still says
    # the delivered code passed.
    assert result["contradicted_refusals"] == ["witness-source-contradicts-change"]
    assert result["selected_implementation"] == good.implementation
    assert result["verdict_on_code"] == "passed"


def test_1765_a_counterexample_without_a_declared_command_is_still_a_verdict(tmp_path):
    """#1750's own collapse, alive in the other half of the same file.

    There are two routes to "the reading says the required state does not hold". The
    sourced route re-runs the recipe's declared `command` and reads its stdout; that is
    the route every #1750 test took. The unsourced route recomputes the observable from
    `witness.raw` in-process against the recipe's declared `absent` tokens -- no command.

    #1750 bucketed only `witness-source-contradicts-change` into `contradicted_refusals`,
    so on the unsourced route the top level said `verdict_on_code = "not-established"`
    ("no reading decided") while the same receipt's `reading_states` said `contradicts`.
    A real counterexample was filed as "I could not read", which is defect (2) again.

    Measured before the fix, through the real `replay()`:

        unsourced counterexample: verdict_on_code='not-established'
                                  reading_states={<candidate>: 'contradicts'}

    The two faces of one receipt disagreed. This pins them together on both routes, and
    pins the neighbouring cell so the fix cannot be earned by widening the word: a
    transcript that carries neither token is still `not-established`.
    """
    contradicted = {"probe": "git status --porcelain",
                    "state": {"observable_state_holds": False},
                    "raw": "?? .helpagent.lock"}
    failed = choose([candidate()], [event(candidate(), witness=contradicted)])

    # The unsourced route: no `command` in the spec (BASE's spec is `absent`-only).
    only = only_event(failed)
    assert only["witness_state"] == "contradicted"
    assert only["reading_state"] == "contradicts"
    assert "witness-contradicts-change" in only["reject_reasons"]
    # Both routes land in the same bucket, so the one word a caller reads is right.
    assert failed["contradicted_refusals"] == ["witness-contradicts-change"]
    assert failed["verdict_on_code"] == "failed"
    # And the top-level reasons name it, so a reader who never looks at a candidate still
    # sees which of the two happened.
    assert "witness-contradicts-change" in failed["refusal_reasons"]

    # The receipt must never disagree with itself: whatever `verdict_on_code` says, the
    # per-observation face it is derived from has to say the same thing.
    for states in failed["reading_states"].values():
        assert (states == "contradicts") == (failed["verdict_on_code"] == "failed")

    # Negative control: an unsourced transcript that decides NOTHING must not be dragged
    # into "failed" by the widened bucket. Same recipe, empty reading.
    silent = choose([candidate(3, b"quiet\n")],
                    [event(candidate(3, b"quiet\n"), witness={"probe": "p", "state": {},
                                                              "raw": ""})])
    assert silent["verdict_on_code"] == "not-established"
    assert silent["contradicted_refusals"] == []
