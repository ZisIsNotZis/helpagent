**English** | [简体中文](README.zh-CN.md)

<img src="assets/logo.svg" alt="helpagent" width="200">

# helpagent

**项目状态 · 未完成（2026-11-26）**。已关闭公开测量轮，从干净远端树复跑 reproduce.py 与引文审计，506 解引用、0 缺失。Vibe 的后续小模型工作流目标仍开放。 封存已结束研究结论，以独立协议和合适对照验收下一项收益。

### A coding harness wrapped around a 4B local model, measured to its pre-registered end — with the losing half of the record kept.

**It answers one question with evidence instead of a demo: does a program wrapped around a small
local model code better than the same model driving a free-form CLI? The measured answer here is
"not established, and probably not as built" — and every decisive number still re-derives offline
from this repository in one command.**

> **Status: archived research.** The campaign ran to its pre-registered end. None of the three
> goals was established and none was disproved; the product this was built toward does not exist.
> What it produced is a measurement protocol, three verdicts and a body of retracted claims — now
> written as a paper a person can read and check without running a model. The campaign cannot be
> extended from this checkout: it ran a local 4B model on a GPU, and the machine holding it now has
> none ([`docs/3_REQUIREMENT.md#no-gpu-and-none-expected-on-this-machine`](docs/3_REQUIREMENT.md#no-gpu-and-none-expected-on-this-machine)).

**Here to run a task?** Start with [Run a task on your own repository](#run-a-task-on-your-own-repository).
The default branch, `master`, is for reproducing the paper and does not contain `bench/run_task.py`.

## 1. Read the result

| what | where |
| --- | --- |
| the whole campaign as one paper — abstract, protocol, three verdicts, negative results, limits, numbers appendix | [`docs/paper/preprint.md`](docs/paper/preprint.md) |
| every decisive number, its source and the command that re-derives it | `python3 reproduce.py`, then [`docs/paper/numbers.md`](docs/paper/numbers.md) |
| the verdicts, and what they cannot carry | [`docs/2_GOAL.md`](docs/2_GOAL.md) |
| the harness' design and its one flow | [`docs/6_ARCHITECTURE.md`](docs/6_ARCHITECTURE.md) |
| what was tried and lost, with numbers | [`docs/8_DETAIL.md`](docs/8_DETAIL.md) |
| order of work, and what is deliberately not on it | [`docs/0_ROADMAP.md`](docs/0_ROADMAP.md) |

The three verdicts, in one line each: capability parity with the mature CLI is **INCONCLUSIVE** at
the pre-registered margin (`24.640/40` tasks vs `24.960/40`, delta `−0.320`, task-clustered 95%
interval `[−3.520, +3.080]`); verification is **partly informative, not as stated**, at about twice
the baseline's token count; the tree-of-children bundle is **NEGATIVE** (`14/70` runs fixed against
`47/70` for a plain leaf).

## 2. Quick start

**Reproduce the paper:** the commands below clone the default branch (`master`).
**Run a task:** skip this clone and follow [Run a task on your own repository](#run-a-task-on-your-own-repository),
which starts with its own clone of `site/entry-docs`. The task runner is not on `master`.

```sh
git clone https://github.com/ZisIsNotZis/helpagent && cd helpagent
python3 reproduce.py                 # every decisive number, from committed rows only
python3 docs/paper/check_citations.py   # the paper still quotes those numbers: 0 unresolved
```

After cloning, no install, model, network, or 2 GB campaign archive is needed: reproduction reads
`bench/projection/` (half a megabyte, tracked) and fails loudly on a starved or zero-row input.
Reading the paper needs nothing at all: [`docs/paper/preprint.md`](docs/paper/preprint.md).

## 3. What it does

The harness is a deterministic program; the model is a contract-bound fallback node. Every model
call is one bounded step with a typed input and output, used only where no deterministic code can
do the job. The surrounding flow — plan, implement, test, review, claim — is ordinary code with
budgets, and deterministic checks own every fact that can be computed
([`docs/1_PROBLEM.md`](docs/1_PROBLEM.md)).

One run takes a task from the corpus (a `request.md` and a broken `repo/`) through planning into a
small node structure with ranked approaches, implementation plus a test that must fail first, an
independently authored test and a graded review, and one claim gate that decides whether the run
may declare the task fixed — recording which evidence carried the claim.

The blind protocol is the point, and it is what makes the numbers worth reading:

- **The grader's tests never enter the run.** Each task's own withheld suite scores it on a
  pristine copy afterwards ([`bench/external_score.py`](bench/external_score.py)).
- **Anything a run could do to its own scoreboard is refused or restored**, and the attempt is
  recorded: grader-owned paths are reset, `sys.path`-shadowing files are never applied.
- **Evidence is a machine-readable pytest report** on a private path with a per-run canary and the
  expected test ids. An exit status is never evidence.
- **One claim gate.** Exactly one function can grant a claim
  (`harness/leaf.py::claim_decision`), and a structural test fails the suite if any other path
  could produce one.

## 4. What works now

- **The gate** — unit, contract, corpus-integrity and tamper-guard tests; no model required.
  The last recorded Linux/Python 3.14 unit and contract run on `site/entry-docs` was
  `1393 passed`, exit `0`, on `0859922677270193e795682e9fa3941dda8382bb`. It was not rerun
  for this documentation change. That result does not cover `master`, whose last reported
  gate was red (40 failing node IDs). Ten suites that lived only in working trees at the time
  were **not** in that run — four read source that exists only
  uncommitted (`bench.golden_bugfix.make_model`, `ExternalScore.landed`), one fails collection
  against this revision, three depend on host details (UTF-8 mode, interpreter path, integer
  overflow), and one, `test_run_task_review_export`, looks like a real disagreement and is the
  first thing I would look at next.
- **One task end to end** — leaf flow plus evidence trail on disk (`bench/v2_leaf.py`).
- **Any repo with a pytest suite, one command** — `bench/run_task.py` points at a local repository,
  runs the leaf flow in an isolated copy, delivers a diff and a trajectory, and grades the result
  with the repository's own pytest suite under `tests/`. Without such a suite it still finishes
  honestly and exits `3` with no review tree. Scripted arms and their exit codes are under
  [Develop](#6-develop); the paid provider is untested.
- **A blind sweep** — claimed vs what the external grader actually found, table and trajectories
  (`bench/v2_sweep.py`, `bench/external_score.py`).
- **The tree driver** — the multi-node bundle that the campaign measured and rejected
  (`bench/v2_tree.py`).
- **The `pi` baseline arm** — the mature CLI on the same model, for the head-to-head
  (`bench/pi_baseline.py`).
- **Offline reproduction** — `reproduce.py` recomputes the paper's numbers and refuses a key it
  does not print; `bench/checks/m1_acceptance.py` states the acceptance as an exit code;
  `bench/checks/docs_layout.py` keeps `docs/` filed by level.

## 5. Architecture

Two halves that never share a process: the harness that does the work, and the grader that scores
it. The harness (`harness/`) is the kernel and the flow — envelopes, the leaf loop, the claim gate,
the node tree, budget, the ledger and verification records. The drivers (`bench/`) run the
harness, grade the result and reduce the numbers: one task, a sweep, a tree, the baseline, the
external grader, the projection that the reproduction entry point reads. The model speaks only
through one envelope-typed interface (`harness/model.py`), and the fair comparison precondition
that makes the two arms comparable is stated in
[`docs/6_ARCHITECTURE.md#fair-comparison-precondition`](docs/6_ARCHITECTURE.md#fair-comparison-precondition).

```
.
├── harness/          the kernel and the flow: envelopes, leaf loop, claim gate, tree, budget, ledger
├── bench/
│   ├── corpus/       T-01..T-35: request.md, broken repo/, checks.py, solution.md
│   ├── anchor/       A-01..A-05, the five anchor tasks
│   ├── v2_*.py       the drivers: leaf, tree, sweep, measure
│   ├── external_score.py, pi_baseline.py   the blind grader and the baseline arm
│   ├── projection/   the committed rows reproduce.py reads
│   └── runs/evidence/  the curated evidence; bench/runs/wave1/ (2.0 GB) is untracked, hash-verified
├── tests/            the gate: kernel invariants, flow rules, corpus integrity, tamper guard
├── docs/             the current fact: levels 1..9 plus the preprint in docs/paper/
├── .scratch/         the work record behind it — narrative, not truth
└── reproduce.py      every decisive number, offline
```

`docs/` is the current fact; `.scratch/` is what produced it; a conflict resolves for `docs/`.

## 6. Develop

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/); dependencies are PyPI-visible only.

```sh
uv sync --frozen --python 3.14        # dev deps from the committed lock; does not rewrite it
uv run pytest -q -p no:warnings      # unit + contract; see the measured scope in §4
python3 reproduce.py                 # the numbers still recompute
python3 docs/paper/check_citations.py
python3 bench/checks/m1_acceptance.py   # the frozen tag and HEAD both re-derive
```

A task needs a local llama.cpp server; start it, check `/health`, then drive one task:

```sh
uv run python bench/v2_leaf.py --task bench/corpus/T-02-off-by-one \
  --server http://127.0.0.1:8834 --calls 24 --deadline-hours 0.25
```

### Run a task on your own repository

Start here from a directory that does not yet contain `helpagent-entry`. You need Linux, Git,
[`uv`](https://docs.astral.sh/uv/) and Python 3.14. **Clone `site/entry-docs`, not the default
`master`: `master` does not have this runner.**

**1. Get the code and install the locked dependencies.** The clone needs network access; the
install may also need it on a cold cache. `--frozen` uses the committed lockfile without rewriting it.

```sh
git clone --branch site/entry-docs --single-branch https://github.com/ZisIsNotZis/helpagent helpagent-entry &&
cd helpagent-entry &&
uv sync --frozen --python 3.14
```

**2. Run the scripted example offline.** Once step 1 succeeds, stay in the same shell and
directory. No network, API key, or model is needed. The example creates a disposable repository
and uses a fixed reply. It passes only if the runner exits `0` **and** `run.json` confirms the
expected file changed, the repository tests passed, and the request criterion was satisfied.
Look for `Scripted example passed` at the end; exit `0` from the runner alone is not enough.
On WSL, leave `TMPDIR` unset or point it to Linux storage, not a Windows-mounted directory.

```sh
# Create a disposable repository and a fixed reply.
TOY=$(mktemp -d)
mkdir -p "$TOY/repo/labels" "$TOY/repo/tests"
: > "$TOY/repo/labels/__init__.py"
printf "def label():\n    return 'draft'\n" > "$TOY/repo/labels/display.py"
printf "from labels.display import label\n\n\ndef test_label_is_a_string():\n    assert isinstance(label(), str)\n" > "$TOY/repo/tests/test_public.py"
cat > "$TOY/fake-script.json" <<'EOF'
{"write_test": [{"status": "ok", "comment": "fixture", "file_path": "tests/test_self.py",
                 "content": "from labels.display import label\n\n\ndef test_ac1_preserves_the_requested_case():\n    assert label() == 'Ready'\n"},
                {"status": "ok", "comment": "fixture", "file_path": "labels/display.py",
                 "content": "def label():\n    return 'Ready'\n"}]}
EOF

# Run in the installed environment without syncing or reaching package indexes.
uv run --offline --no-sync python bench/run_task.py --repo "$TOY/repo" \
  --request "Update labels/display.py so label() returns 'Ready' with this exact case." \
  --out "$TOY/try-1" --provider fake --fake-script "$TOY/fake-script.json" &&
uv run --offline --no-sync python - "$TOY/try-1/run.json" <<'PY'
import json
from pathlib import Path
import sys

path = Path(sys.argv[1])
run = json.loads(path.read_text(encoding="utf-8"))
observed = (run["changed"], run["gate_reading"], run["criterion_reading"]["reading"])
if observed != (["labels/display.py"], "passed", "satisfied"):
    raise SystemExit(f"Scripted example did not pass: {observed!r} ({path})")
print(f"Scripted example passed: gate=passed, criterion=satisfied ({path})")
PY
```

The final line names the receipt. This is acceptance of the toy run, not a result for the
HelpAgent engineering gate or a real model. The runner copies `--repo` and applies changes and
runs tests in the copy, not in your working tree. On a repository of your own, supply `--repo`
and `--request`; a scripted reply is a template and must name the paths for that repository.
Bring a pytest suite under `tests/`; without it the runner exits `3`, records
`gate_reading=not-established` (`no-expected-tests`), and produces no review tree. The input need
not be a Git repository.

**Run it the way it is written.** Starting the same command as `.venv/bin/python bench/run_task.py`
(with `.venv/bin` *not* on `PATH`) still exits `0` and looks successful, but records something else
entirely: `claimed=False basis=own-test` and `stop=self-test-unverified`, `changed=[]`, and a
`criterion_reading` of `not-established` — the leaf's own test could not run, because it looks for
`python3` on `PATH`. Same tree, same provider, different reading; that is the difference the entry
labels `missed-success`. `uv run` is what puts the right interpreter first; it is not decoration.

`--out` must be a directory that does not exist yet and must sit outside `--repo`; both are
refusals, not warnings. It then holds four records — `diff.patch`, `trajectory.jsonl`, `run.json`, `delivery.json` —
beside the staged `work/` and `grade/` trees they describe. `run.json` carries the agent's own
claim (`claimed`, `claimed_basis`), the three-word `gate_reading`, the four-word
`criterion_reading` with its counts and whether it moved the exit code, and
`delivered_revision.reason`. Whether your `--repo` was written is a separate key, `writeback`.

**Audit that record afterwards.** `bench/delivery_check.py` re-derives `delivery.json`'s claims
from the bytes on disk instead of believing the record. It takes the file the run just wrote:

```sh
uv run --frozen python bench/delivery_check.py --record "$TOY/try-1/delivery.json"
```

It exits `0` verified, `1` contradicted, `2` could-not-run, `3` not-applicable, and its three
questions are answered separately: `[bytes]` re-hashes the delivered tree against the record's
manifest, `[judge]` replays the recorded pass through a judge **you** supply and pin
(`--trusted-judge`, `--trusted-judge-sha256`) instead of taking the judge from the record, and
`[retention]` checks whether an earlier candidate was actually kept. Measured here on the run block
above: `COULD-NOT-RUN`, exit `2`, with `[bytes] verified`, `[judge] could-not-run: replay requires an
independently approved local judge path and SHA-256`, `[retention] not-applicable`. That `2` is the
honest answer — no judge was approved, so nothing here says the delivered behaviour was measured.

Two things it does not do, both measured. It is not foolproof in the direction you would most want:
changing one byte of the judged tree flipped it to `CONTRADICTED` and exit `1` (`1 differing, 0
missing, 0 extra`), but the tests that ship with it in `tests/unit/` do **not** guard the exit-code
map — setting `NOT_APPLICABLE` from `3` to `0` left all 30 of them green. And it needs the same
install as everything else: a bare `python3` fails at the `pydantic` import before it reads a record.

Every row below was run from a clean `git archive` of this commit with the scripted provider. The
readings are what those runs recorded, not what the source is meant to do. One command re-derives
all of it — five rows and the three guards — by building seven minimal repositories and reading
each process's own exit status, so the table is something you can check rather than believe:

```sh
uv run --frozen python bench/exit_codes.py    # exits 0 only if every arm matches this table
```

That command checks the interpreter before it runs any arm. Given one that cannot import the
entry's dependencies, it prints `CANNOT RUN`, names the exception and the fix, and exits `2` with
the sentence "no arm was attempted, so nothing here is a statement about the exit codes" — rather
than a table of identical failures that would read as broken software. Measured on a bare system
`python3`: `CANNOT RUN … No module named 'pydantic'`, exit `2`. That `2` is the checker's own
verdict about your environment; it is not the entry's exit `2` from the table below.

| exit | `gate_reading` | `criterion_reading` | what it means |
| --- | --- | --- | --- |
| `0` | `passed` | `satisfied` or `not-established` | the repository's tests pass and no observed check contradicts the request |
| `4` | `passed` | `violated` | the tests pass but an observed check contradicted the request. The fifth value, returned only where `0` was |
| `3` | `not-established` | any | the gate took **no reading**: no expected test, no report, a collection error. Nothing here says the tests pass or fail |
| `2` | `passed` | any | `ACCEPTANCE INVALID`: a reading was attempted and could not be taken, so the run does not establish that the behaviour was measured |
| `1` | `failed` or `passed` | any | a reading disagreed — the repository's tests fail, or a caller the run held to (such as `--external-check`) rejected the delivery |

Three guards keep those numbers from lying, each measured: a red gate with a violated row still
exits `1`, so `4` cannot hide `1`; `4` is never returned for a `not-established` reading or an
empty ledger, so "could not tell" never becomes "contradicted"; and `3` is not `2`, because `2`
already means "the gate was green and a later reader could not run".

**`0` is not "the request was met".** It means nothing observed contradicted it. A run that
changed no files has a green gate, no violated criterion and still exits `0`: measured with
`--provider deepseek` and no key at all, where the run changed 0 files, recorded `claimed=false`
and `stop=calls`, and exited `0` while the gate green was simply the untouched suite. Read
`claim`, `changed` and the criterion counts, not the status alone.

### Not measured: the paid and server providers

Neither `--provider deepseek` nor `--provider llama --server <url>` was driven in this checkout, so
neither is the V5/V6 product line in [Roadmap](#8-roadmap); both have been measured only where the
model is scripted. `--provider deepseek` resolves and imports, and with no credential at
`~/.agents/auth.json` it fails cleanly — the run records `TransportError: DeepSeek credential
unavailable` and sends no request. No arm in this checkout ever reached the API. The form, for
completeness, not as a first run:

```sh
uv run python bench/run_task.py --repo path/to/repo \
  --request "<one-paragraph task>" --out runs/try-2 --provider deepseek
```

**Interpreter.** Two interpreters are involved: the leaf starts the repository's own pytest as
`python3 -m pytest` through `PATH`, and the graded gate starts it with the interpreter running
`run_task.py`. Start the command through `uv run` so the `PATH` one has pytest. Under a bare system
`PATH` the run still exits honestly (`stop=self-test-unverified`, nothing applied), but the leaf's
own test cannot run and no review tree is produced. One interpreter having pytest does not mean the
other does.

Server flags, the sweep driver, the corpus contract and how to add a task are in
[`docs/9_IMPLEMENTATION.md`](docs/9_IMPLEMENTATION.md).

## 7. Contribute

[`CONTRIBUTING.md`](CONTRIBUTING.md): this is an archived harness, so a change is worth making only
if it keeps a published result checkable — the gate green, the paper's numbers still re-deriving.
The rules any change must preserve are [`docs/3_REQUIREMENT.md`](docs/3_REQUIREMENT.md).

## 8. Roadmap

**Implemented** — M0: the campaign bytes secured in a declared home and hashed (`53 270` files,
`1 996 009 173` bytes, `bench/manifests/wave1.sha256`). M1: a citable preprint whose every decisive
number recomputes from the repository alone, with the acceptance as an exit code. V1: one task,
fixed, with its evidence. V2: the honest scoreboard.

**Not built, and not planned here** — V3 (zero false successes) closed at `2.20%`, not at zero. V4
(beating the mature CLI at lower cost) is met with an unfavourable answer: parity INCONCLUSIVE and
about `2x` the tokens. V5 and V6 — the product command you could point at your own repository —
were never attempted. The recovery of the harness and the controlled M2 evaluation stay frozen
where a previous round left them, authorised to no node below root
([`docs/0_ROADMAP.md`](docs/0_ROADMAP.md)).

What a future programme would need is stated rather than promised: a corpus with the statistical
power to settle parity, a paired within-task design, an improved-prompt baseline arm, and a clean
single-lane wall-clock comparison. Nothing in this repository is waiting on a worker.

## 9. License

[`LICENSE.md`](LICENSE.md) — GNU AGPL-3.0. Copyright (C) ZisIsNotZis.
