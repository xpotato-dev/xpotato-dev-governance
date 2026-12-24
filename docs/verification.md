# Decide what a successful check proves

[English](verification.md) | [日本語](ja/verification.md)

Use this page when defining a project's checks or interpreting their results.
A check can establish that a specific behavior worked on specific source. It
cannot establish an unstated requirement, independently accept its own design,
or grant permission to release.

For example, a CSV round-trip test can detect corrupted Japanese text. It cannot
show that a first-time user understands the installation instructions. Those are
different requirements and need different observations. For commands to run your
existing checks, see [the verification workflow](standalone-workflow.md).

## Choose a check for the failure you need to detect

Define acceptance criteria before writing the check. An *oracle* is the rule or
reference result used to decide whether an observation passes. Protect it from
changes by the worker whose result it judges.

| Kind of check | Question it answers | Typical example |
| --- | --- | --- |
| Static | Does the source obey a mechanically defined rule? | Types, lint, schema or dependency boundaries. |
| Unit | Does a small piece of logic preserve its rules? | Quoted commas and empty CSV cells. |
| Integration | Do actual components communicate correctly? | A separately launched MCP client/server exchange. |
| End-to-end (E2E) | Can a user complete a critical journey? | Install, initialize, run a check and read its result. |
| Acceptance | Does the result meet the independently defined requirement? | Compare exported records with the required input/output behavior. |
| Nonfunctional | Does it meet a resource, security or reliability limit? | A deadline, recovery after restart or a bounded output size. |

Use the least expensive level that detects the relevant fault. Duplicate tests
only when they detect distinct failures. A coverage percentage alone does not
establish correctness. For a semantic requirement, such as comprehensible
instructions, use independent review as well as applicable mechanical checks.

For each check, declare purpose, scope, who controls its fixtures and oracle,
which boundaries are real or mocked, when it runs, time/concurrency limits, and
how to handle flaky results and retries. A failure report should identify the
requirement or contract, source revision, location, evidence, severity, possible
cause, proposed disposition, reviewer and any unverified scope.

## Set the check plan before execution

Run short checks locally; select PR checks conservatively from affected
contracts. Unknown impact expands the scope. Run the trusted merge/release plan
unless policy establishes equivalent evidence; schedule expensive checks where
appropriate. Track queue time, run time, flaky results, false passes/failures,
escaped defects and rework to improve that plan.

This project's check IDs, stages and timeout budgets live in
`governance/project.json`. They are XDG's settings, not mandatory values for every
consumer. Another project declares its own executables, acceptance rules and
budgets. An incomplete stage must report skipped or unrun work explicitly.

## Understand what the local executor records

`xdg verify --stage pr` runs each declared check in order, without
a shell. It substitutes the current Python interpreter for `{python}` in argv.
Each check and the whole stage have time limits. When the stage budget is
exhausted, remaining checks become `not_run`.

Each check gets a fresh Python bytecode cache. This prevents a same-size edit
within one second from reusing an older compiled module. XDG sets
`PYTHONPYCACHEPREFIX` for the check and its children. For checks launched with
`{python}` or the exact interpreter path used by XDG, it also passes
`-X pycache_prefix=…` so that `-I` and `-E` work. The receipt keeps the declared
and executed arguments. Other interpreters and nested commands that ignore
or override the environment must manage their own caches.

A nonzero exit, missing command, timeout, residual child process, or stdout/stderr
larger than 1 MiB per stream is a nonpass result. Other checks continue while the
stage budget permits. A run produces a unique directory with bounded logs and
an atomically written `result.json`; consult that file rather than inferring
success from the final line of a command's output.

The report records command arguments, actual exit status, times, durations, log
hashes, registry snapshot, Git HEAD and source fingerprints before execution and
after each check. Uncommitted changes are supported and identified. Any observed
source or HEAD change prevents an overall pass, even if a later check restores
it. See [the workflow](standalone-workflow.md) for exit codes and output paths.

## Know what the source fingerprint excludes

A fingerprint identifies the source observed during this run. It includes Git
tracked files and nonignored untracked files, deletions and executable modes.
Ignored dependencies and external symbolic-link targets are outside this
boundary. Submodules and special source files are unsupported. A change made
and restored within one check can escape the before/after comparisons.

The released v0.4.7 local executor uses POSIX process facilities on Linux or WSL.
The [native Windows candidate](windows-local-verification.md) uses a Windows Job for cleanup without elevation.
This is not a general Windows release or a port of the host controller.
The installed-consumer acceptance procedure has not been run on native macOS.
Commands run with the invoking user's OS permissions. This is local observation,
not an immutable sandbox, an attestation of isolated execution or semantic
acceptance.

## Require a current report at handoff

XDG can be installed and never run. In an existing project, keep the registry;
do not repeat `init`. Before editing, use `xdg context --path PATH` and
`xdg plan --stage local`. [Match the plan to the change](velocity.md):
use the cheapest sufficient **declared** plan, not a shorter list chosen after a failure.

For a trusted, standalone Linux or WSL checkout with the default hooks directory,
the project owner can install the optional branch guard from the repository's
top-level directory, as an ordinary user.
Use the installed tool, not a candidate-supplied script. Stop on error: do not
replace a hook, shared directory or existing hook manager.

```sh
(
  set -eu
  test -d .git/hooks
  test ! -L .git
  test ! -L .git/hooks
  if git config --get core.hooksPath >/dev/null; then exit 1; fi
  guard=$(type -P xdg-pre-push)
  [[ "$guard" = /* && -x "$guard" ]]
  hook=.git/hooks/pre-push
  test ! -L "$hook"
  test ! -e "$hook"
  umask 077
  set -C
  printf '#!/bin/bash\nexec %q "$@"\n' "$guard" > "$hook"
  chmod 700 "$hook"
)
```

After committing on an ordinary branch, verify and pass this run's
`report_path` to Git (remote `origin`). Use a fresh private directory outside
the checkout: existing projects might not ignore the default `.evidence/`.
Keep reports needed for later review before the temporary directory expires.

```sh
(
  set -eu
  run=$(mktemp -d)
  xdg verify --stage local --output "$run"
  set -- "$run"/run-*/result.json
  test "$#" -eq 1
  XDG_REPORT="$1" git push origin HEAD
)
```

The hook reads the receipt and logs; it does not run
project tests. Missing or stale evidence stops the push. Commit any outstanding
changes and verify again. Use the same Python executable for both steps; a
receipt from another virtual environment will not match. The hook supports one branch update, not batch pushes,
tag delivery or deletions. The hook names an absolute path so
an uninstalled tool stops the push. To undo, remove only the hook you installed.

A local hook is a reminder with a stop, not a trust boundary. It is not cloned
and cannot protect API updates. In trusted, required CI for a two-parent test
merge, use a fresh absolute output directory and Git IDs supplied by the event,
not the report. Fetch the merge and both parents. In the same checkout and
Python environment, with XDG and the project dependencies already installed:

```sh
set -eu
xdg verify --stage pr --output "$FRESH_DIR"
xdg verify --stage pr --revision "$TESTED_SHA" --base "$BASE_SHA" --head "$HEAD_SHA" \
  --check-report "$FRESH_DIR"/run-*/result.json
```

An absent, extra, failed or mismatched run fails this step, even if unrelated
checks are green. A branch-only job omits both parent options. A clean checkout
must reproduce the committed bytes, including file modes and link text.
Automatic line ending changes and filters such as Git LFS can break this comparison. A test merge with reversed
parents or no changes against the base is refused.
`--check-report` checks consistency, not authenticity: a writer could replace a
report and its logs. Protect the verifier and required check independently of
the change. Revalidate the current base and head before publication. A workflow
in a pull request cannot set repository protection or grant its own acceptance.

## Carry the result into review

Review evidence must identify the candidate, base policy, environment, commands,
actual results and independent approval. A local green check does not authorize
release. The executor's `overall_approval` and completion/authentication flags
remain false. XDG's CI uses the same declared plan and retains its reports on
success and failure; an authorized reviewer and release process still decide
what those reports establish. See [contracts and permissions](policy-contracts.md)
and [completion](continuity.md).
