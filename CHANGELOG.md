# Changelog

## Unreleased

- Publish S3 groups in parallel with a separate lock per group. Upgrade all
  writers together. Contention waits up to 300 seconds per acquisition by
  default. See the [S3 publishing guide](README.md#publishing-reports-to-s3).
- Reuse report rows in the existing S3 navigation JSON. The first publication
  upgrades legacy groups automatically. Run `allure-history-s3-refresh-gui`
  after changing published snapshots outside Core.
- Recover legacy `.history/` trends when `history/` is empty.
- Customize GitLab executor links and export report coordinates through
  `allure-history.env` after publication.


### Changed

- Core bundles checksum-verified `terryrankine/s5cmd` 2.4.2 for batch transfers
  of S3 report files, history and retry backups. Custom images need this
  binary on `PATH` for `publish-job`. Boto3 still handles navigation, locking,
  rollback and deletion.

### Removed

- The image no longer installs `curl`. Custom jobs that invoke it must
  provide it in their own image.
- Removed the standalone Python entry points for smoke checks, indexing
  and pruning. Use `allure-history smoke` for Pages checks. `build-report`
  handles indexing and retention. `allure-history index` creates a separate
  preview and does not update the source tree.

## 2026.13.0 (2026-12-13)

Publish Allure reports directly to S3 from GitLab CI or GitHub Actions.
Core restores the group's history and uploads the new report without
downloading the full archive. You can keep MR and PR comments without
setting up Pages, a storage branch or a Git push token.

### Added

- Use `group-path` on Pages or S3 to keep separate histories, `latest/` links
  and retention limits for each project, environment or browser.
- Preview navigation for existing reports, including timestamped archives,
  without moving or regenerating them. On S3, you can refresh the entire
  archive's navigation and roll back those changes from a saved plan.
- Select an exact Allure CLI 2.x version with `allure-version` in compatible
  adapters or `ALLURE_HISTORY_CLI_VERSION` when running Core directly.

Use these settings under `inputs` in GitLab or `with` in GitHub Actions.
For a separate Firefox history, change the last path segment to `firefox`.

```yaml
s3-uri: s3://reports/team/checkout
public-url: https://reports.example.com/team/checkout
group-path: dev/checkout/preview/chrome
allure-version: "2.42.0"
```

### Changed

- Core now bundles Allure CLI **2.46.2**. Omit `allure-version` to use it
  without a download. To keep **2.42.0**, use the setting above. Core fetches
  the requested version from Maven Central and checks its SHA-256 and CLI
  version before generating the report. A failed check stops the job.
- Core releases use `YYYY.CORE.0`. This is the 13th version of 2026, counting
  the earlier monorepo releases. The GitLab and GitHub adapters have
  independent release numbers. Choose an adapter that pins Core `2026.13.0`
  to use `allure-version`.

### Fixed

- Retrying the same report ID no longer duplicates its history entries.
  Pages publishers rebuild if another job updates the storage branch.
- S3 skips incomplete uploads and rejects stale navigation plans. If a
  replacement upload fails, Core attempts to restore the previous snapshot.
- MR and PR comments link to the report overview when there are no failed
  or broken tests. GitLab also finds existing comments on later pages.

### Upgrade notes

- The default layout remains `environment/branch`. Changing `group-path`
  starts a new history without moving previous reports. Reserved names such
  as `latest`, `history`, `data` and `job_*` also apply to the default layout.
- Set `reports-to-keep` to at least 1 (default 30). Pages and local storage
  keep the newest reports by time. S3 keeps the highest numeric job IDs.
  Empty reports and overlapping input and output directories now fail the job.
- For S3 publication, use a dedicated prefix below the bucket root and an
  endpoint that supports conditional writes and deletes. Navigation rollback
  cannot recover expired reports.

## 2026.4.1 (2026-10-26)

### Changed

- Renamed the project to `allure-history-core` and aligned adapter names,
  generated report metadata, and the runtime installation path.

### Added

- The runtime image now includes checksum-verified `s5cmd` 2.3.0 binaries for
  AMD64 and ARM64 S3-compatible storage workflows.

## 2026.2.11 (2026-06-28)

### Changed

- Released the post-2026.2.10 GitLab adapter changes for the shared publish
  job runtime flow in `allure-history-core`.
- Updated generated indexes with branch-level latest-report navigation,
  dedicated history links, generator version links, and related layout fixes.
- Improved merge request comments so existing notes are updated when possible
  and GitLab API auth, permission, and network failures are easier to diagnose.
- Hardened the runtime helper with required command checks, image tag
  validation, configurable paths, and fallback collection of `allure-results`
  from dependency artifacts.

### Notes

- This release contains the GitLab, index, MR-comment, and runtime-helper
  changes that landed after `2026.2.10`.
- Earlier GitLab component history remains in the
  [`allure-history-gitlab` changelog][allure-history-gitlab-changelog].

## 2026.2.10 (2026-06-14)

### Changed

- Prepared the extracted core runtime line for use by provider-specific
  adapters.

## 2026.2.9 (2026-06-14)

### Changed

- The provider-neutral runtime that previously lived inside
  `allure-history-gitlab` was extracted into `allure-history-core`.
- Report generation, history restoration, retention, index generation, and
  Pages smoke checks were separated into the shared core runtime so provider
  adapters can reuse the same behavior.

[allure-history-gitlab-changelog]: https://gitlab.com/aleksandr-kotlyar/allure-history-gitlab/-/blob/master/CHANGELOG.md
