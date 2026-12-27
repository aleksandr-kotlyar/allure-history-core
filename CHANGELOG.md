# Changelog

## Unreleased

### Changed

- **Breaking for S3 writers** — serialize publication and `cleanup --apply`
  in one CI group per archive before upgrading. Core no longer acquires
  namespace or parent locks in S3. Remove `ALLURE_HISTORY_S3_LOCK_TIMEOUT`
  and `ALLURE_HISTORY_LOCK_TIMEOUT` from CI. See [#21](https://gitlab.com/aleksandr-kotlyar/allure-history-core/-/issues/21).

### Removed

- Removed the standalone S3 `index` and `refresh-gui` commands and the
  `allure-history-s3-refresh-gui` wrapper. Remove standalone navigation jobs
  before upgrading. The publisher and cleanup update navigation.
  Local `allure-history index` remains available.

## 2026.14.0

S3 publishers can now run in parallel across namespaces. Jobs updating
the same history wait up to 300 seconds by default for the namespace lock.

**S3 publication no longer expires older reports.** The publisher ignores
`REPORTS_TO_KEEP` on S3. Schedule cleanup separately for each namespace
with a retention policy.

### Upgrading S3 archives

- Pause publication and cleanup while upgrading all writers and maintenance
  jobs that share a prefix. Reserve each report path for Core. Cleanup removes
  every file under an expired report, including attachments and custom files.
- Use `allure-history-s3 cleanup` with `--path` and `--before` to preview
  expired reports in one namespace. Add `--apply` to delete them. History
  stays until the last report expires. See the [cleanup guide](https://gitlab.com/aleksandr-kotlyar/allure-history-core/-/blob/2026.14.0/README.md#cleaning-up-s3-by-age).
- A retry overwrites the report in place and removes obsolete files after
  publication. Core attempts to restore shared history and navigation on
  failure. If a replacement stops midway, retry the same report ID in a
  clean workspace to repair the files at the original URL.

### Added

- Choose `job` (default), `datetime` or `datetime-hash` for report directories.
  Retrying the same report ID in the same namespace preserves its URL.
- Set upstream build links, names and creation times in downstream pipelines.
  Successful GitLab publications export the report URL, ID and group in
  `allure-history.env`.
- Use `--path` and `--recursive` to preview or repair navigation in one part
  of an S3 archive. Set `ALLURE_DEFAULT_NS` to select the primary namespace.
- Set `REPORTS_TO_KEEP=0` to keep all reports on Pages. The default is 30.

### Changed

- Core embeds navigation data in `index.html`, reuses indexed report rows
  and migrates legacy indexes on write. It imports trends from `.history/`
  when `history/` is empty.
- The image bundles checksum-verified `terryrankine/s5cmd` 2.4.2 for batch
  uploads and legacy history imports. Custom images need this binary on
  `PATH` for S3 publication.

### Removed

- The image no longer includes `curl`. Custom jobs that use it must supply it.
- Use `allure-history smoke` for Pages checks, `allure-history index` for a
  separate navigation preview and `allure-history build-report` for local
  retention. The standalone Python entry points for those tasks are gone.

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
