# Changelog

## Unreleased

### Added

- Incremental S3 publishing for GitLab and GitHub, with per-group history,
  retention, latest links, MR/PR comments and GitHub Action outputs.
- Custom group paths for Pages and S3, with separate history for each group.
- Navigation previews for existing reports, including timestamped archives.
  S3 supports metadata-only indexing, GUI refresh and resumable navigation
  rollback from a saved plan.
- Optional `ALLURE_HISTORY_CLI_VERSION` for generating a report with another
  exact Allure 2.x release. Matching versions require no download.

### Changed

- The runtime now bundles Allure CLI 2.46.2 (previously 2.42.0).
- Core versions use `YYYY.CORE.0`. GitLab publishes the tested manifest and
  records its digest before suggesting a component update and syncing the
  default branch and original release tag to GitHub. GitHub Actions copies
  the same manifest to GHCR.

### Fixed

- Repeated jobs no longer double-count history. Empty reports, overlapping
  output paths and nonpositive retention limits are rejected.
- Pages publishers rebuild against concurrent branch updates. Local and Git
  retention use report times. S3 retains its numeric job ID window.
- S3 ignores incomplete uploads, restores replaced snapshots on upload failure
  and checks for changed navigation before applying a plan.
- MR and PR comments use the published report status and link to the overview
  for clean runs. GitLab also searches later pages for existing comments.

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
