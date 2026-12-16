# ACK workflow migration

`ansible/tox-ansible` was audited for AAP-103650. Its ACK event entry
point is `.github/workflows/ack.yml`. The migration removes the privileged
PR trigger rather than requesting an event-policy exception.

## Checks and automation

- `ack.yml` runs on `pull_request` with read-only contents and PR permissions.
  It does not receive inherited secrets, check out code, or write labels.
  Existing merge-group triggers are retained and complete without PR metadata.
- As in the Portal migration, an existing `breaking`, `chore`, `feat`, or `fix`
  label passes the check. A matching conventional title or breaking-change body
  also passes while the trusted follow-up applies its labels. This deliberately
  avoids waiting for a label-write event that GitHub's token does not retrigger.
- `ack-update.yml` listens for completed ACK runs. The shared implementation
  fetches the run and current PR through GitHub's API and matches repository,
  source workflow, branch, and head SHA. Closed, stale, and ambiguous PRs are
  skipped. Canceled or unrelated source runs cannot authorize writes.
- Only the trusted follow-up gets PR write permissions. It never checks out PR
  code, restores a PR cache, or reads PR artifacts. Labels use current API data.
- The optional `BOT_PAT` or `ANSIBUDDY_BOT_PAT` enables DevTools project enrollment
  and auto-merge for Dependabot, pre-commit.ci, and Renovate bot authors. Auto-merge
  requires the validated head SHA. Missing bot credentials skip those optional
  operations; label writes use the repository token.
- Existing push workflows remain responsible for release drafts. The previous
  ACK release-update step was unreachable with its configured PR event types.

## Coverage analysis boundary

The Sonar follow-up validates the completed source run through GitHub's API and
resolves PR identity by exact repository, branch, and SHA. It no longer accepts
a PR number from an artifact or runs a PR checkout helper from downloaded data.
Coverage artifacts come only from that run and are downloaded outside the source
checkout. The scanner reads allowlisted settings staged from the default branch,
uses pinned actions, and disables dependency/SCA execution for untrusted sources.
Checkout credentials are not persisted. Only analysis runs against PR source;
no PR build, dependency install, or script executes with the scanner token.
PR and same-repository push analysis remain supported. Custom post callers
also retain their scheduled, manual, release, and merge-group source events.

## Rollout and verification

Use AAP-103650 to record acceptance evidence; do not close it until the live
checks below have results and run URLs. The migrated PR-event ACK must run real
jobs and succeed before merge; legacy target-triggered success is not proof.
Trusted followers only run after their definitions exist on the default branch.
Local mocks or green legacy Sonar results cannot validate the new production
permissions, secrets, or required-check behavior.

1. Shared team-devtools PR #551 has merged. Both trusted follower calls pin reviewed
   merge commit `5c301590627b226ba341527cecedaefb00f23bf4` on shared main. A new trusted
   follow-up runs only after its definition exists on the default branch.
2. Smoke-test a same-repository PR and a fork PR. Verify conventional title edits,
   label additions/removals, and new commits rerun ACK, and labels are applied
   without 403 errors. Unclassified PRs must fail until classified.
3. Confirm the existing ACK required-check name and merge-queue behavior where
   configured. Verify stale runs cannot label or auto-merge a newer PR revision.
4. The shared execution job selects `environment: ack`; GitHub does not support
   that keyword on a caller job using a reusable workflow. Keep the named bot
   secret mappings: environment secrets take precedence over passed repository
   or organization secrets with the same names. Verify token availability and
   scopes, project enrollment and auto-merge, or record explicit N/A if optional
   credentials are absent. Ordinary contributors must never qualify via PR text.
5. Where Sonar is configured, verify source-commit analysis and coverage on a
   fork PR and a push to the default branch. Preserve required check names.
6. Record workflow-focused checks, CI results, and post-merge smoke results in
   AAP-103650. Local mocks do not establish that production permissions, secrets,
   or required-check settings are configured correctly.

Portal migrated independently in ansible-backstage-plugins PRs #971 and #1146.
It no longer calls the shared ACK workflow in that implementation.

[GitHub workflow-run security](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run)

[GitHub reusable workflow environment secrets](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows#using-inputs-and-secrets-in-a-reusable-workflow)

## ACK execution and governance

The PR check is inlined from shared `ack-check.yml` at revision
`5c301590627b226ba341527cecedaefb00f23bf4` to avoid the observed cross-repository
reusable-workflow startup failure. The workflow and job stay `ack`, preserving
`ack / ack`. It uses only contents/PR read permissions and a pinned GitHub
script action, with no checkout, inherited secrets, or release tooling.
`actions: read` is needed by followers to inspect source runs, not by this
check, which only reads the PR API. Merge-group handling is retained.

Classification accepts the listed category labels or conventional title/body
metadata, including from external contributors. It checks release category,
not maintainer approval. Required human review and merge authorization remain
separate repository controls; this check must not be represented as approval.
Production acceptance must explicitly verify this classification policy as
well as source-run success and trusted label/bot behavior.

The pinned coverage follower has a known external Python report-pattern issue.
Its existence check and green legacy Sonar runs do not prove Python coverage
imports through the hardened path. Keep coverage acceptance open until the
shared correction has scan evidence and this caller is re-pinned.
