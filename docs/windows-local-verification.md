# Native Windows local verification (candidate)

This backend runs the project's declared, trusted commands as the current Windows user. It is not a sandbox. You do not need a service, administrator rights, a second machine, WSL or a GitHub account to run a local check. The existing Windows/WSL procedure remains available. The optional LocalHost controller, GitHub writes/merges and repository publication are not provided by this backend.

## First run with a temporary installation

This is an unreleased source candidate, not the v0.4.7 release. Native macOS has not been tested. Start in the candidate checkout with Git and uv installed. These commands change only this shell and temporary folders, not your existing XDG installation:

```powershell
# Run at the root of this trusted candidate source checkout.
$preview = Join-Path $env:TEMP ("xdg-preview-" + [guid]::NewGuid())
uv venv --python 3.12 $preview
if ($LASTEXITCODE -ne 0) { throw "Cannot create private preview" }
uv pip install --python (Join-Path $preview "Scripts\python.exe") .
if ($LASTEXITCODE -ne 0) { throw "Cannot install candidate" }
$env:PATH = (Join-Path $preview "Scripts") + ";" + $env:PATH
xdg --help
```

For a first run without an existing XDG project, create this disposable fixture. Skip this block for existing configured projects.

```powershell
$project = Join-Path $env:TEMP ("xdg-example-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $project | Out-Null
Set-Location $project
git init -q
[IO.File]::WriteAllBytes((Join-Path $project "check.py"), [Text.Encoding]::ASCII.GetBytes("assert 2 + 3 == 5" + [char]10))
# Pass JSON without relying on PowerShell-version-specific quoting.
'import json, subprocess; subprocess.run(["xdg", "init", "--project-id", "addition", "--goal", "Add two numbers", "--criterion", "2+3=5", "--check-argv", json.dumps(["{python}", "check.py"])], check=True)' | python -
if ($LASTEXITCODE -ne 0) { throw "Init failed" }
git add check.py .gitignore governance
git -c user.name=Fixture -c user.email=fixture@example.invalid -c commit.gpgsign=false commit -qm "Register addition check"
if ($LASTEXITCODE -ne 0) { throw "Commit failed" }
```

From an existing PowerShell session with Git, uv, XDG and the project's test dependencies installed, go to the **root of a trusted project that already has an XDG registry**. Do not repeat `init` for an existing registry. Use an absolute temporary output folder outside the checkout.

```powershell
xdg validate
if ($LASTEXITCODE -ne 0) { throw "Invalid registry" }
xdg plan --stage local
if ($LASTEXITCODE -ne 0) { throw "Invalid plan" }
# Inspect the plan. Only run commands you trust.
$revision = git rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw "Expected a committed checkout" }
$output = Join-Path $env:TEMP ("xdg-check-" + [guid]::NewGuid())
$result = xdg verify --stage local --output $output
if ($LASTEXITCODE -ne 0) { throw "The local check did not pass" }
$report = ($result | ConvertFrom-Json).report_path
xdg verify --stage local --revision $revision --check-report $report
if ($LASTEXITCODE -ne 0) { throw "Report does not match this checkout" }
```

A clean Git *status* does not guarantee that working file bytes match the commit. End-of-line conversion can make a Windows checkout appear clean while the committed bytes differ. Check the project's declared checkout requirements before handoff. Do not switch off fingerprint checks or change the user's global Git configuration. Report replay requires the exact source, committed modes, link representations and installed verifier environment. Reparse-point source entries (including junctions) are not supported by this first native adapter. Windows checkouts unable to represent them do not qualify. Use the documented Linux/WSL workflow for repositories that require POSIX tools or executable modes Windows does not preserve.

The native verifier requires Windows 10 or later and a process environment permitting a nested Job at creation. It will not run a check without assigning the tree to the Job; it does not try to elevate or leave a parent Job. For a check command use an explicit native `.exe` or a native executable found on absolute PATH entries. `{python}` selects the installed interpreter. Batch scripts (`.cmd`, `.bat`) are not launched implicitly. Declare the actual interpreter and script when that is the intended portable command, then run the new plan. Each output stream retains at most 1 MiB; timeouts, excess output or lingering descendants are non-success. Keep secrets out of the check environment. These are local machine results only: evidence authentication, overall approval and completion authorization remain false.

If the repository already has project-owned LF checkout rules, use them. Otherwise, for a separate clean verification clone of an LF-based project, clone with the per-clone Git configuration "git clone --config core.autocrlf=false <url> <new-dir>" *before checkout*. Do not change the existing working tree or global settings. An ordinary clone that rewrites bytes can run local checks yet be ineligible for strict handoff.
