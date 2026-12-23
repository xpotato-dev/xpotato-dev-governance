# Optional GitHub CI observation for a trusted publication host

The ordinary XDG CLI and local verification do not need GitHub, `gh`, keys, a service or administrator privileges. `devgov.github_ci` is an opt-in **read-only** acquisition adapter for a separately chosen trusted host. It does not install repository settings, initialize trust, issue/sign a receipt, authorize a merge, merge or publish anything.

## Supported boundary

Initially select one required, hard-failing job in a same-repository GitHub-hosted `pull_request` workflow. The trusted host must already select the stable repo/owner/PR IDs, exact current base and head refs and SHAs, tested SHA and source digest, run ID and current attempt, exact reviewed workflow path/ID/blob/content hash, job key/name, ordered required step names, project/target/stage/profile/snapshot/gate and intended issuer. A discovered observation is not a delegation. A worker must not create the scope or control its authentication transport.

Use the existing [capture steps](../../examples/pr-merge-evidence.yml) before running repository code. Select the approved workflow blob, capture the actual tested checkout and ordered parents, repository and workflow identities, attempt and job context, then upload the single `pr-merge.json` as `pr-merge-RUN_ID-ATTEMPT`. Name the capture and upload steps as in the example; configure both as the first two required steps, followed by the actual mandatory checks. A previous capture without the versioned fields cannot be accepted by this adapter. Keep the same tested checkout for the actual job. The workflow itself and its oracle must be independently reviewed, pinned and protected; a candidate-generated, self-described workflow does not establish trusted CI. Independently select the expected step names from that exact workflow. Forks, reusable workflows at other workflow SHAs, soft-failing workflows (including a workflow with `continue-on-error`), anonymous or unknown identities and evidence formats outside the supported scope are held. For a multi-job or multi-workflow policy, each required job needs its own properly attributable capture and separately verified evidence; this single-job observer does not assert all other CI jobs or gates.

The adapter uses the existing `publication.merge_candidate` with the independently acquired local Git objects (worktree root; no candidate commands or filters). It checks ordered parents, complete source digest and changes, API stable IDs and live tips, last run/current exact attempt, required actual job/step outcomes, approved workflow blob/bytes, a unique attempt-specific unexpired artifact, provider digest versus downloaded ZIP, and exactly one bounded regular capture JSON. It reads the relevant live metadata a second time before returning. It does not trust the run's head SHA as the checkout SHA. Missing, stale, ambiguous, partial/paginated-incomplete, mismatched and unavailable evidence raises `ObservationHeld`. It does not choose another run or try another identity.

## Connect a read-only acquisition transport

An operator may use a host-owned GET transport with the interface `get(relative_api_endpoint, max_bytes) -> bytes`. There is also the optional `GhGetTransport(absolute_gh_executable, approved_sha256)` for an already authenticated, independently managed GitHub CLI. It verifies the executable fingerprint, uses a bounded no-shell GET invocation against github.com, suppresses prompts/stderr and does not run login/token commands or print credentials. None of this creates a new trust relationship. Keep it inaccessible to the candidate. If it cannot read the exact attempt/job/artifact endpoints, hold. Do not substitute summary results, manually provided URLs, or a worker's generic authentication. See the official [run](https://docs.github.com/en/rest/actions/workflow-runs), [job](https://docs.github.com/en/rest/actions/workflow-jobs), [artifact](https://docs.github.com/en/rest/actions/artifacts) and [workflow variables](https://docs.github.com/en/actions/reference/workflows-and-actions/variables) contracts.

```python
from devgov.github_ci import GitHubCIObserver, GitHubCIScope, GhGetTransport

# Values from the trusted host's independently approved scope, not PR input.
scope = GitHubCIScope(**host_selected_scope)
transport = GhGetTransport(host_selected_gh, host_selected_gh_sha256)
observation = GitHubCIObserver(trusted_worktree_root, transport).observe(scope)
# Existing publication binding shape; raw evidence remains within the host.
expected = observation.publication
# Preserve observation.evidence_json and observation.capture_archive.
# observation.evidence_sha256 checks that exact observation manifest.
assert not observation.receipt_issued and not observation.evidence_authenticated
```

The evidence manifest is canonical bytes; the archive remains separate exact bytes and its SHA is recorded. Store them in a candidate-external, bounded evidence store and recheck the bytes and expiry before any independently authorized issuance. The observer does not verify a signing key or declare the result authenticated evidence. It also does not independently parse all test log semantics, create an XDG `check_report`, certify a package, issue a norm acceptance, or support a real release. Check the reviewed job definition and actual required test outcome. E.g., the Hub's required mTLS TAP-name/no-skip checks must already be hard-failing steps in the pinned workflow; a Windows GUI soft-fail must not be reported as success.

A trusted issuer may, only after checking the retained evidence, exact gate-specific principal and live source, use the existing EvidenceAuthority and host policy. The strict existing `observation.publication` must equal the returned `expected` unchanged; detailed evidence, including stable IDs/attempt/workflow/blob/steps/archive digest, belongs in its separately retained bytes and authenticated evidence reference. The surrounding merge request binds **revision=head SHA** and **source_sha256=tested merge source**. Any check-report readback must run in the original trusted CI environment. Do not rewrite a downloaded report's original paths or claim it was rechecked there. PublicationController, scoped L0/norm acceptance, independent protected-change authorization, issuer custody, exact gate mapping, live re-observation and a genuinely joint conditional writer remain separate requirements. Standard GitHub merge's head-SHA parameter does not by itself protect the base. This module has no merge operation.

The tests use isolated real Git objects and synthetic API responses. They prove shape and refusal behavior only, not a deployed observer identity or a successful real GitHub capture.
