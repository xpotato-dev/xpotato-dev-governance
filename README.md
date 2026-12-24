# Xpotato Development Governance (XDG)

![XDG connects test evidence with the change under review](docs/hero.svg)

[![GitHub Actions: Bootstrap checks on main](https://github.com/xpotato-dev/xpotato-dev-governance/actions/workflows/bootstrap.yml/badge.svg?branch=main&event=push)](https://github.com/xpotato-dev/xpotato-dev-governance/actions/workflows/bootstrap.yml?query=branch%3Amain) [![Release: v0.4.7](https://img.shields.io/badge/release-v0.4.7-6d28d9)](https://github.com/xpotato-dev/xpotato-dev-governance/releases/tag/v0.4.7) [![Python requirement: 3.10 or newer](https://img.shields.io/badge/Python-3.10%2B-0369a1)](pyproject.toml) [![License: Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-475569)](LICENSE)

Run your existing tests with `xdg verify` and keep the command, logs, and fingerprint of the source they checked, including uncommitted edits.

**[Run your first check](#quick-start)** · [Installation](#installation) · [Replay a real fix](docs/development-demo.md) · [日本語](README.ja.md)

The optional local controller can invalidate a prior review with `xdg host sync` when the reviewed files change, even if tests still pass.

## Features

- Record goals, acceptance criteria and project rules in `governance/`.
- Run check plans and save JSON reports, command logs and source fingerprints.
- Retrieve requirements and rules relevant to a file or task through the CLI or MCP.
- Persist pending work, run authorized commands and manage bounded retries with the optional local controller.

## Installation

The released v0.4.7 local verifier runs on Linux or Windows through WSL. If you are testing this **unreleased Windows-native candidate**, use the [PowerShell first-run guide](docs/windows-local-verification.md); it verifies a local project without WSL or administrator rights. Native macOS has not been verified for this candidate.

Use Linux or Windows through WSL, with Bash, Git and
[uv](https://docs.astral.sh/uv/getting-started/installation/). uv manages XDG's
Python environment and downloads Python 3.12 if needed. Installation needs
internet access; the example below needs no model account or Node.js.

Install [version 0.4.7](https://github.com/xpotato-dev/xpotato-dev-governance/releases/tag/v0.4.7) from this repository.

```sh
uv tool install --python 3.12 git+https://github.com/xpotato-dev/xpotato-dev-governance.git@v0.4.7
export PATH="$(uv tool dir --bin):$PATH"
xdg --help
```

`xdg`, `xdg-mcp` and `xdg-pre-push` are now available in this terminal, including after changing
directories. Run `uv tool update-shell` to make the tool directory available in
new terminals. For installation troubleshooting, see
[Your first project](docs/getting-started.md).

## Quick start

Run these commands in the same Bash terminal. They create a temporary Git project
with an addition function and a check that `add(2, 3)` returns `5`.

```sh
xdg_example_dir="$(mktemp -d)"
cd "$xdg_example_dir"
git init -q

cat > calculator.py <<'PY'
def add(a, b):
    return a + b
PY

cat > check_add.py <<'PY'
from calculator import add
if add(2, 3) != 5:
    raise AssertionError("Expected add(2, 3) to return 5")
PY

xdg --root . init \
  --project-id addition-example \
  --goal 'Add two numbers' \
  --criterion 'add(2, 3) returns 5' \
  --check-argv '["{python}", "check_add.py"]'

git add calculator.py check_add.py .gitignore governance
git -c user.name="XDG Example" -c user.email="xdg-example@example.invalid" \
  commit -qm "Register addition check"

xdg --root . validate
xdg --root . plan --stage local
xdg --root . verify --stage local --pretty
```

`init` creates `governance/`; the commit records the example's initial source.
`init`'s message about an external host refers to the optional controller described
below. You can run this check without configuring a host.
`validate` checks the configuration, and `plan` lists the command without running
it. `verify` substitutes XDG's Python interpreter for `{python}`, runs
`check_add.py`, and returns a JSON report containing
`"status": "pass"` and `"program_completion_authorized": false`. Reports and command
logs are saved under `.evidence/verification/` in the example project.
Read the top-level `status` for the whole run, `source_before.source_sha256` for
the initial fingerprint and `report_path` for the saved result. Git ignores
`.evidence/`. To hand off results to another checkout, first check for sensitive
data and share the necessary records separately.

This example checks only `add(2, 3)`. Choose checks that cover your project's
requirements; product completion also requires independent acceptance. For a
walkthrough of a failing check, an implementation repair and a successful rerun,
follow [Your first project](docs/getting-started.md).

## Use existing tests

Start at the root of a trusted Git project with at least one commit and no
`governance/` yet. This example assumes export tests in `tests/` that use only
the Python standard library. Adapt the ID, goal, criterion and command to
your project. `{python}` uses XDG's interpreter. Specify your own runner if
your tests need extra dependencies.

```sh
xdg init --project-id export-checks --goal 'Preserve exported data' \
  --criterion 'Export tests pass' \
  --check-argv '["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"]'
xdg plan --stage local
xdg verify --stage local --pretty
```

`init` creates `governance/` and adds missing exclusions to `.gitignore`.
It refuses to replace an existing configuration. Inspect the command in
`plan` before running it. Check the stderr log next to `report_path` for
the expected tests. Some versions of unittest can exit successfully with
zero tests. Review the generated diff, commit the configuration you want
to share and rerun verification against that commit.

Already configured? Do not run `init` again. [Require a current report before a
push or CI handoff](docs/verification.md). Installing XDG alone does not enforce
its use. The optional branch guard checks the local plan, not release approval.

## Automated execution

The optional controller needs a database outside the project checkout, permission
rules, execution commands or model profiles, and trusted review evidence.
Unattended continuation also needs scheduling; installation starts no agents.
See [Local controller](docs/local-host.md) and [Operations](docs/operations.md).

Commands run with the controller's OS-user permissions. Supply a separate
account, container or external execution service when isolation is required;
the controller itself does not provide isolation.

## Documentation

| Task | Guide |
| --- | --- |
| Run checks in an initialized project | [Standalone workflow](docs/standalone-workflow.md) |
| Understand goals, evidence and acceptance | [Concepts](docs/concepts.md) · [Visual guide](docs/visual-guide.md) |
| Inspect CI usage and follow a failed check through a fix | [Usage and measurement](docs/maintainers/usage.md) |
| Check implementation and operating evidence | [Implementation status](docs/implementation-status.md) |
| Connect a coding command or model API | [Model execution](docs/model-execution.md) |
| Connect an AI client or integrate an existing tool | [MCP](docs/mcp.md) · [Embedding XDG](docs/integration-boundary.md) |
| Use the separate Node evaluators | [Node package](packages/xdg-core/README.md) |

See the [documentation index](docs/README.md) for all user, operator and API guides.

## Development

For suspected vulnerabilities, follow the [private reporting instructions](SECURITY.md).
See [Contributing](CONTRIBUTING.md) for environment setup, issue reporting and the
required verification plan. Developing XDG itself requires Node.js 24+ and npm in
addition to Python and Git.

## License

XDG uses [Apache License 2.0](LICENSE). Attribution and the origins of imported
code are recorded in [NOTICE](NOTICE) and
[PROVENANCE.json](packages/xdg-core/PROVENANCE.json).
