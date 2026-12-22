# Where XDG has run

[English](usage.md) | [日本語](../ja/maintainers/usage.md)

Developers evaluating XDG and maintainers tracking its use can inspect how
often checks ran on real changes and follow a failed check through a fix.
XDG sends no usage data from users' machines.

## XDG's own development

The [Bootstrap checks baseline](usage-baseline.jsonl) starts on 9 December
2026 UTC and ends with the [0.4.5 run on main](https://github.com/Xpotato1024/xpotato-dev-governance/actions/runs/48687073256).
Of 64 runs, we excluded 24 branch pushes that could duplicate PR work.

| Event | Attempts | Verification passed | Failed | No report found |
| --- | ---: | ---: | ---: | ---: |
| Pull request | 22 | 20 | 1 | 1 |
| Push to main | 18 | 14 | 0 | 4 |
| Total | 40 | 34 | 1 | 5 |

- We found verification reports for 35 of 40 attempts (87.5%). All 35 revisions were distinct. No source change was observed during those checks. We left five early runs without available reports unclassified even when the workflow succeeded.
- Median verification time was 33.711 seconds and the 95th percentile was 55.064 seconds. These exclude setup and queue time.
- **Three reports identify version 0.4.5** (two PR runs and one on main). Each passed all seven checks. Version-specific counts exclude 12 reports with unknown versions. PR and post-merge runs count separately and may cover the same change.

### A failure followed by a fix

On [PR #2's first run](https://github.com/Xpotato1024/xpotato-dev-governance/actions/runs/48355421448/job/148487172598),
only the acceptance check `CHK-006` failed. Its [error log](https://github.com/Xpotato1024/xpotato-dev-governance/actions/runs/48355421448/artifacts/16311500158)
reported a missing `setuptools` module during the [package build](https://github.com/Xpotato1024/xpotato-dev-governance/blob/9010a4926fa3082789f52f0eccd66d338074a96b/scripts/acceptance.py#L33).
After [the development dependencies and CI install step changed](https://github.com/Xpotato1024/xpotato-dev-governance/commit/237b6e01df97b82a52a109d0927a0130310cf554),
the [next run](https://github.com/Xpotato1024/xpotato-dev-governance/actions/runs/48356312574/job/148490383484)
passed all seven checks, including the unchanged acceptance test. This case
predates 0.4.5. The log can expire. The verified SHA-256 of `006.stderr.log`
was `c7ad5ad82991d6ec7868e98e80f983a67d791f17dd55c70074d4f3df88db2c11`.

## A trial in another project

We registered the existing tests from [a README skill change](https://github.com/xpotato-skills/development/pull/4)
by the same maintainer in a temporary checkout. [Install XDG 0.4.5](https://github.com/Xpotato1024/xpotato-dev-governance/releases/tag/v0.4.5)
and run the following in Bash.

```sh
trial="$(mktemp -d)"
git clone https://github.com/xpotato-skills/development.git "$trial"
cd "$trial"
git checkout --detach c61168d3bc96a5434fdd02c324c638fdcc7f514c
xdg init --project-id readme-skill --goal 'Check the skills repository' \
  --criterion 'All six output boundary tests pass' \
  --check-argv '["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"]'
xdg plan --stage local
xdg verify --stage local --pretty
cat .evidence/verification/run-*/001.stderr.log
```

The first run took 0.268 seconds and passed six existing tests. A repeat
returned the same `source_before.source_sha256` of
`765bac048187f5e653bfb686f2642c686ad714fc97dcbe3535a1c42da347927c`.
The uncommitted generated `.gitignore` and `governance/` explain `dirty: true`.
They stayed in the trial checkout. This demonstrates running and recording
existing checks for issues such as unintended license text in generated output.
These tests do not measure README readability.

## Recalculate and collect

Run these commands at the XDG repository root with Python 3.10 or later.

```sh
python3 scripts/usage_metrics.py summarize docs/maintainers/usage-baseline.jsonl
python3 scripts/usage_metrics.py summarize docs/maintainers/usage-baseline.jsonl --version 0.4.5
```

To submit a batch, keep local checks and independent reviews for the
individual changes. Combine reviewed heads on an `integration/*` branch
in this repository and open a draft PR against `main`. Mark it ready once
to run [Bootstrap](../../.github/workflows/bootstrap.yml) on the test merge.
An authorized client can do this with `gh pr ready NUMBER`. A workflow's
`GITHUB_TOKEN` cannot trigger this event.
Opening, pushing, merging and tagging do not start Bootstrap. The job
checks the public main, PR head and test-merge refs against its event.
A failed read stops handoff. The trusted publisher must check again at merge.
If **either** parent changes, return to draft and mark ready again; do not
rerun the old event. At [handoff](../verification.md), require a passing
receipt for the exact merge, base and head. A branch name, skipped job or
old receipt grants no approval. Keep separate release, formal and continuity
checks.

Each candidate attempt collects one row even after verification failure in the
job summary and an `xdg-usage-*` artifact. Historical main pushes still count;
skipped jobs have no row. If GitHub reports a skipped job as a successful run,
inspect the job before classifying an absent row. Download and archive reviewed rows
before the retention period of up to 90 days expires. Sign in with GitHub CLI
and use Bash in a trusted checkout to combine available rows with the baseline.

```sh
dest="$(mktemp -d)"
gh api --paginate 'repos/Xpotato1024/xpotato-dev-governance/actions/workflows/bootstrap.yml/runs?per_page=100' --jq '.workflow_runs[] | select(.status=="completed" and .conclusion!="skipped" and (.event=="pull_request" or (.event=="push" and .head_branch=="main"))) | {run:.id,attempt:.run_attempt,event:.event}' > "$dest/runs.jsonl"
gh run download -R Xpotato1024/xpotato-dev-governance -p 'xdg-usage-*' -D "$dest"
mapfile -d '' files < <(find "$dest" -name xdg-usage.jsonl -print0)
python3 scripts/usage_metrics.py summarize --inventory "$dest/runs.jsonl" docs/maintainers/usage-baseline.jsonl "${files[@]}"
```

- The baseline uses the `xdg verify --stage pr` JSON and package installation records in job logs. Look up a row's `run` at `https://github.com/Xpotato1024/xpotato-dev-governance/actions/runs/<run>`. New runs use `result.json` and installed package metadata. PR rows identify the tested merge revision.
- The [script](../../scripts/usage_metrics.py) deduplicates identical run ID and attempt pairs and rejects conflicting rows. Reruns count as separate attempts. The 95th percentile uses nearest rank, rounding 95% of the sample size up.
- Missing or inconsistent reports (`missing`, `invalid`) contribute neither outcomes nor times. `check_slots` counts planned checks. `unpassed` includes checks that never ran. Cancellations before collection and expired artifacts can leave no row. The command compares rows with completed GitHub runs. Investigate both attempts without rows (`coverage.absent`) and rows without matching attempts (`unmatched_records`).
- Rows omit commands, log text, paths and usernames. Regular CI logs and receipts have separate retention. PR code generates its own artifacts without attestation. A later demo step can fail after verification passes. Check overall CI status, independent acceptance and any claims of automatic repair separately.

The [replay](../development-demo.md) and the separate trial are outside the
40 attempts. Third-party retention and time savings remain unmeasured.
For future projects with permission to publish, record the time window, PRs
checked out of eligible PRs, failed checks, corrective diffs, rerun results and
independent acceptance for each project.
