# CodeQL alert remediation plan

Task 673 reported three open CodeQL alerts for `adult-sub-monitor` on
2026-11-30: two medium-severity workflow permission alerts and one high-severity
URL substring sanitization alert. This plan covers those three alerts only.

## Findings and remediation

### Alerts 1 and 2: missing workflow permissions

- **Location:** `.github/workflows/ci.yml`, `lint` and `test` jobs.
- **Finding:** the workflow has no top-level `permissions` block, so the
  `GITHUB_TOKEN` permissions for those jobs inherit the repository default.
- **Change:** add a workflow-level `permissions: contents: read` block. Keep
  the `release` job's existing explicit `contents: write` and `packages: write`
  grants; that job needs them to push the release tag and publish the image.
  The job-level block overrides the read-only workflow default for release.
- **Validation:** inspect the workflow diff to confirm the read-only default
  applies to `lint` and `test`, while `release` retains only its two required
  write permissions. Confirm CodeQL closes both alerts after the updated
  workflow is analyzed on the default branch.

### Alert 3: incomplete URL substring sanitization

- **Location:** `tests/sites/test_wowgirls_platform.py:166`.
- **Finding:** the test checks that `"wowgirls.com"` occurs anywhere in the
  thumbnail URL. An unrelated host or path could satisfy that assertion.
- **Assessment:** this is a test-only finding, not a reported production
  sanitization path. The fixture uses `content-cdn.wowgirls.com`, and the
  scraper resolves its thumbnail with `urljoin`.
- **Change:** replace the substring assertion with an equality assertion for
  the complete expected URL:
  `https://content-cdn.wowgirls.com/abc123/icon.jpg`.
- **Validation:** run the required project workflow (`make lintfix && make lint
  && make test`) and confirm CodeQL closes the alert after analysis. Do not
  dismiss the alert as a false positive; the assertion can be made precise.

## Delivery and acceptance

Implement the changes on a feature branch and submit them through the project
PR workflow. Accept the remediation when CI passes and a default-branch CodeQL
analysis reports all three alerts fixed. Recheck the repository's current alert
state after analysis rather than treating a successful CI run as evidence that
CodeQL has updated its results.
