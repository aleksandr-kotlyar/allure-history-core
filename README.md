# Allure History Core

Provider-neutral runtime and CLI for static Allure report history.

`allure-history-core` owns report generation, history restoration, retention,
navigation indexes, executor metadata, and public Pages smoke checks. CI adapters
such as `allure-history-gitlab` and `allure-history-github` remain responsible for
downloading artifacts, preparing the persistent storage tree, pushing it, and
deploying Pages.

## Projects

| Project | Responsibility |
| --- | --- |
| [allure-history-core](https://gitlab.com/aleksandr-kotlyar/allure-history-core) | Report generation, history, retention, and indexes. |
| [allure-history-gitlab](https://gitlab.com/aleksandr-kotlyar/allure-history-gitlab) | GitLab CI/CD, GitLab Pages, and merge request integration. |
| [allure-history-github](https://github.com/aleksandr-kotlyar/allure-history-github) | GitHub Actions, GitHub Pages, and pull request integration. |

Core development, issues, merge requests, and releases are maintained on GitLab.
GitLab CI syncs the default branch and the original release tag to GitHub on each release.

## CLI

Generate and update one report:

```bash
allure-history build-report \
  --results-dir allure-results \
  --public-dir pages-worktree/public \
  --environment dev \
  --branch feature-login \
  --report-id 123 \
  --pages-base-url https://example.github.io/project \
  --ci-name "GitHub Actions" \
  --ci-type github \
  --build-url https://github.com/example/project/actions/runs/123 \
  --build-name "GitHub Actions Run 123"
```

Create a stable branch slug:

```bash
allure-history slug "Feature/Login"
```

Smoke published Pages:

```bash
allure-history smoke \
  --base-url https://example.github.io/project \
  --environment dev \
  --branch feature-login \
  --report job_123
```

## Runtime Contract

Pages and local builds keep 30 snapshots per group by default.
Set `--reports-to-keep` (`REPORTS_TO_KEEP` in CI) to `0` to keep all snapshots.
History and indexes still update, and retries can still replace the same
snapshot. Negative values are rejected. S3 publication keeps all prior runs.
Use [separate cleanup](#cleaning-up-s3-by-age) to expire them by age.

The `build-report` command expects an existing or empty public storage tree. It:

1. Restores `{public}/{environment}/{branch}/history` into the Allure results.
2. Writes `executor.json`.
3. Runs `allure generate`.
4. Stores the `job_{report-id}` snapshot after checking the generated index and
   confirming that the summary contains at least one test.
5. Refreshes branch history and `.modified_at` metadata.
6. Prunes old snapshots and regenerates navigation indexes and `latest/`.

The command does not clone, commit, push, or deploy. Those operations remain in
the provider adapter.

Pages and local builds keep the newest dated reports across all naming
formats. A tie uses the numeric job ID or the timestamp in a dated folder.
An undated report stays outside the limit with a warning. A late job that would
immediately expire fails before replacing a snapshot or history.
S3 publication has no count limit.

### Allure CLI version

Core bundles Allure 2.46.2. Pages and S3 publishers accept an optional
`allure-version` input. For direct CLI use, set `ALLURE_HISTORY_CLI_VERSION`
before running `build-report` or `publish-job`. For example, set it to `2.42.0`
to generate a report with the previous CLI.

An empty or matching version uses the installed CLI without a download.
Another exact `2.x.y` version requires access to Maven Central. Core verifies
the archive's SHA-256, extracts it into a temporary directory for this report
and removes it afterwards. An invalid version or failed download stops the job.
Indexing existing reports does not run Allure.

## Custom report groups

Set `--group-path` to place each new report in a custom relative directory,
instead of `{environment}/{branch}`. For example, add this to `build-report`:

```bash
--group-path "$QA_ENV/$CI_PROJECT_NAME/$NAMESPACE"
```

With `dev`, `qa_python`, and `qa-mdsp-latest`, Core creates:

```text
public/dev/qa_python/qa-mdsp-latest/
  job_123/
  job_124/
  latest/
  history/
```

If a group also contains subgroups, its `latest/` link and badge select only
its own direct reports. Folders without direct reports can still show the latest
report from their descendants.

The path can have one or many levels. Directories and navigation are created
automatically. CI expands the variables before calling Core; Core accepts the
resulting path literally, without evaluating variables or templates. Spaces and
Unicode names are preserved on disk and encoded in URLs. `--environment` and
`--branch` are optional when `--group-path` is set. Omitting it keeps the default
`{environment}/{branch}` layout.

Each exact group path has its own Allure history, `latest/`, and snapshot
retention. Include the branch or project in the path when they must have separate
histories. Snapshot IDs must be unique within a group; publishing the same ID
replaces that snapshot. Core removes matching URL-linked trend and test entries
from the history copy passed to Allure before a retry.
Changing the path starts a new group; it does not move
old reports. Core's JSON output includes `group_path`, `snapshot_dir`, and the
actual `report_url`; executor links and adapter comments use the same path.

Paths must be relative, with no empty, `.` or `..` segments, backslashes, or
control characters. Core reserves `job_*` and `YYYY-MM-DD_HH-MM-SS` (optionally
followed by `-<hex SHA>`) for reports. Everything below such a directory belongs
to that report, including nested `index.html` files. Group paths also exclude
`history`, `.history`, `latest`, `widgets`, `data`, `index.html`, and `.modified_at`.
A group cannot pass through an existing report, file, or symlink.

The CI adapters accept `ALLURE_HISTORY_GROUP_PATH`. Their GitLab component,
GitHub action, and reusable workflow expose it as `group-path`. Use CI variables
in GitLab and expressions such as `${{ github.event.repository.name }}` in
GitHub. The S3 publisher updates the navigation for this path when it uploads
a report.

Public smoke checks accept the same path:

```bash
allure-history smoke --base-url https://reports.example.test \
  --group-path dev/qa_python/qa-mdsp-latest --report job_124
```

## Existing report navigation

Build a separate HTML preview from a local tree of existing reports:

```bash
ALLURE_HISTORY_SHOW_INTRO=false ALLURE_HISTORY_SHOW_FOOTER=false \
allure-history index \
  --public-dir existing-reports \
  --output-dir navigation-preview \
  --report-base-url https://reports.example.test/prefix \
  --public-title "QA reports"
```

The output contains navigation pages and `latest/` redirects only. Directory
links stay relative to the preview; report links point to their original public
URLs. The source tree is never changed, no Allure CLI is invoked, and retention
does not run. The output must be empty and outside the source tree.

Choose a navigation directory as the root. Groups can be nested to any depth,
as in `{environment}/{project}/{namespace}/{YYYY-MM-DD_HH-MM-SS}/`. Both
`history/` and `.history/` are hidden. Core skips `job_*` and timestamped reports
until their own `index.html` exists. It also recognises imported reports with
an `index.html` and a `widgets/` or `data/` directory. Indexing stops at the
report boundary even if summary JSON is missing or malformed. Symbolic links
are not followed. `build-report` keeps its default layout unless `--group-path`
is supplied; retention is scoped to the selected group.

Sorting uses `.modified_at`, the timestamp folder name, or summary start time;
numeric jobs retain their ID fallback. Filesystem download times do not decide
which report is latest. Reports without usable time metadata display `n/a`.
`ALLURE_HISTORY_SHOW_INTRO=false` removes the entire project-summary banner;
`ALLURE_HISTORY_SHOW_FOOTER=false` remains the existing footer switch. Both
default to visible in the legacy Pages flow. License notices remain in source.

## CI executor links

For downstream pipelines, set `ALLURE_HISTORY_BUILD_URL` and
`ALLURE_HISTORY_BUILD_NAME` to identify the upstream build in Allure.
Empty values keep the GitLab pipeline or GitHub Actions run defaults. Set
`ALLURE_UPSTREAM_CREATED_AT` to use the source run time for sorting. The report URL
and build order still belong to the published snapshot on Pages or S3.

Successful GitLab `publish-job` commands write `allure-history.env` for downstream
jobs with `ALLURE_REPORT_URL`, `ALLURE_REPORT_ID` and `ALLURE_REPORT_GROUP`.
Reserve that path for the publisher. A retry clears any old dotenv file before
starting. The existing JSON output describes the local build and can exist even
if the upload failed. For Pages, success means the storage push and local Pages
artifact preparation completed. GitLab deploys the site afterwards.

## Publishing reports to S3

The Core image includes boto3 and
[s5cmd 2.4.2](https://github.com/terryrankine/s5cmd/releases/tag/v2.4.2)
for Linux amd64 and arm64. GitLab and GitHub runners need no separate
installation. If you build your own image, include this version of
`s5cmd` on `PATH` for `publish-job`.

`publish-job` restores the current group's history, generates a report, uploads
the snapshot and trends, then updates navigation. GitLab/GitHub metadata, optional MR/PR
comments, and GitHub outputs come from the same CI adapters as the git-backed
publisher. No storage branch, Git push token, or Pages deployment is needed.

```bash
ALLURE_HISTORY_GROUP_PATH="$QA_ENV/$CI_PROJECT_NAME/$NAMESPACE" \
allure-history-s3 publish-job --provider gitlab \
  --s3-uri s3://reports/team/project \
  --public-url https://reports.example.test/team/project
```

Use `--provider github` in GitHub Actions. The provider reads the same normal CI
variables and `allure-results`/`jobid` artifacts as its existing adapter. Optional
`ALLURE_HISTORY_RESULTS_DIR`, `ENV`, and `ALLURE_HISTORY_GROUP_PATH` retain their
existing meanings. `--public-title` defaults to `allure-history`; the intro banner
is hidden unless `ALLURE_HISTORY_SHOW_INTRO=true`. `--public-url` describes the
report origin, independently of the API endpoint or Pages. GitLab comments read
the actual report URL from Core output, so `CI_PAGES_URL` is not required here.

For each group, the publisher reads `history/` first. If it is empty, the
publisher reads legacy `.history/` and leaves it untouched. New trends always
go to `history/`. A single conditional GET per current history file supplies
the data for generation and the metadata needed to restore shared history
if publication fails. A failed listing or download stops publication.

The default workspace is `allure-s3/public`; it must be empty before publication.
It contains the new report, current history and a sparse navigation tree, rather
than a complete copy suitable for deployment elsewhere. Listings use
`Delimiter=/`. Recursive object listings are limited to the current history,
the snapshot being retried. Retained reports and
unrelated files are preserved.

Each navigation `index.html` embeds a non-executable JSON block
(`script#allure-navigation`) with a timestamp in each report row.
The latest pointer contains only the report path. Core also reads earlier
indexes with directory and latest timestamps.

S3 publication writes `.modified_at` only inside each report. Existing namespace
markers are left untouched during publication. Routine publication lists
only the current namespace. Creating a namespace also reads the affected
parent navigation. A legacy group with a page and
redirect can migrate without reading its parents. Older pages
can still use `.allure-history-navigation.json`. Without either pointer,
Core discovers the subtree through folder listings and report metadata.

For the current group, Core matches cached rows against a live listing and
renders retained rows directly from the embedded JSON. With a complete
index, Core reuses the initial listings of the namespace, history and target
report. The index write still checks its ETag.
Only new or invalid rows need individual report metadata. The first publication
without a usable index discovers the reports once. A retry rebuilds its row from the replacement report. After a successful
publication Core retires verified sidecars. A failure at this last step leaves
the new report, trend and index published together. The publisher reuses indexed metadata for other reports.
Republish a report with its original ID to update its entry after a change.

Core migrates a page when it writes that page. It verifies the uploaded HTML
before deleting a recognised legacy JSON file with its original ETag.
Existing neighbouring pages are left alone. New pages need no separate JSON.

Core sends explicit file lists to `s5cmd run` for batch uploads of report
assets and history, and for legacy history imports. Each batch uses the endpoint,
region and credentials resolved by boto3. Core uploads the report entry page
only after all assets succeed.

Boto3 handles single files, navigation, conditional writes and deletion.
S3 publishing keeps every previous run, even if `REPORTS_TO_KEEP` is set.
A retry replaces the same snapshot. After successful publication,
Core deletes obsolete files inside that report, including leftovers from
interrupted uploads and legacy files. Reserve that path exclusively for Core.
Schedule cleanup separately according to your storage policy.

Publication requires a **dedicated non-root prefix**. All publishers and cleanup
jobs for the same tree must use the same prefix. Avoid overlapping prefixes.
The S3 endpoint must enforce conditional writes and deletes through
`If-Match` and `If-None-Match`. Set `--public-url` to the public address of that
prefix. Keep AWS credentials in the CI job.

The credential chain and endpoint settings are the standard
[boto3 configuration](https://docs.aws.amazon.com/boto3/latest/guide/credentials.html).
Use `AWS_ENDPOINT_URL_S3` or a shared AWS config for an S3-compatible endpoint.
For path-style addressing, add the following to the shared config.

```ini
[default]
s3 =
    addressing_style = path
```

### Serialize S3 writers in CI

Use **one queue per archive** for all `publish-job` and `cleanup --apply`
jobs, from the first history read to the last write. Different branches and
environments can update the same parent and root indexes. Only disjoint
archive roots can use separate queues.

Both CI adapters map `environment` to `ENV` (default `dev`) and `group-path`
to `ALLURE_HISTORY_GROUP_PATH`. Without a custom path, GitLab uses
`ENV/CI_COMMIT_REF_SLUG` and GitHub uses `ENV/` plus the slug of
`GITHUB_HEAD_REF` or `GITHUB_REF_NAME`. These settings select the history
within the archive. The queue stays the same.

- **GitLab** — use the S3 component's `resource-group` input and set the
  same [`resource_group`](https://docs.gitlab.com/ci/yaml/#resource_group)
  on the cleanup job. The default is `allure-history-s3`. To override it,
  set `resource-group: "$ALLURE_HISTORY_S3_GROUP"` with a project variable.
- **GitHub** — the reusable S3 workflow uses `concurrency-group`, then the
  repository variable `ALLURE_HISTORY_S3_GROUP`, then `allure-history-s3`. For a direct
  `/s3` action or CLI job, set the same
  [`concurrency`](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idconcurrency)
  on each writer, including cleanup. Use the same group with `queue: max`
  to keep multiple pending jobs.

One project or repository must own the archive. CI groups cannot coordinate
across projects, providers or direct CLI runs. Pause all writers before
maintenance outside CI. See [the decision and trade-offs](https://gitlab.com/aleksandr-kotlyar/allure-history-core/-/issues/21).

**Upgrading** — drain old jobs, remove standalone S3 navigation jobs and
configure the queue on every writer before resuming. Core ignores old lock
timeouts and reserves `.allure-history-locks/` at the archive root so leftover
objects stay out of navigation.

A retry of a live report defers the timestamp and summary until the entry page
is ready. Core attempts to restore shared history and navigation on failure.
S3 writes are atomic per object. A failed transfer can leave partial files
or a mix of old and new files at the report URL. Until its entry page is
present, a new report stays out of navigation and retention. Keep snapshot
IDs unique within a group and retry a failed publication with the same ID
in a clean workspace.

## Cleaning up S3 by age

Use a separate schedule to choose the cutoff for **one exact namespace**.
Skip namespaces with unlimited retention. Core reads the embedded report rows
from the namespace index in one GET. Preview prints `Candidate:` lines. Preview
and runs with no candidates perform no writes. Legacy indexes with separate
metadata require additional reads.

```sh
allure-history-s3 cleanup --s3-uri s3://reports/team \
  --path dev/app/feature --before 2026-01-01T00:00:00Z
```

With `--apply` and at least one candidate, Core checks the live listing and
re-reads the index if its ETag changed. The indexed report date (`modified_at`)
determines expiration. Only dates strictly older than the cutoff qualify.
An unknown date keeps the report with a warning.

Reserve each report prefix exclusively for Core. Cleanup lists the keys
under each expired report once and deletes **everything under that prefix**,
including custom attachments and legacy files. It does not read individual
report markers or check file name digests. Cleanup never scans retained
report contents. It keeps history while at least one report remains.

Mixed trees are skipped. Cleanup refuses truncated indexes and stops if
the namespace contains unrecognized files outside report prefixes.
If a nonempty namespace has no index, cleanup stops. Publish a report in
that namespace to rebuild its index before retrying cleanup.

Cleanup deletes expired reports before updating navigation. Each delete
checks the listed ETag. When the last report expires, Core removes the
namespace, including its history and `latest/`, then updates only its
immediate parent's index and managed `latest/`. All parent directories
remain in place, even when empty. For example, removing `dev/app/master/`
keeps `dev/app/` and leaves the indexes for `dev/` and the archive root untouched.

After an interruption, retry `cleanup --apply` with the same path and cutoff.
Core skips expired prefixes already gone. If the namespace is gone but the
parent index still lists it as a namespace, the retry finishes the parent
update. A completed cleanup can be repeated without writes.

## Development

```bash
python3 -m pip install -r requirements.txt
pytest
```

The image includes both `allure-history-github` and `allure-history-gitlab`
adapters. The GitHub adapter restores and updates the storage branch, runs Core,
and exports `report-url` and `public-dir` through `GITHUB_OUTPUT`. GitHub Pages
deployment remains in the calling workflow.

## Release versions

Core uses `YYYY.CORE.0`. Use the year of the Core tag pipeline and increment
the middle number once per published version, including bug fixes. The first
version each year is `YYYY.1.0`. Existing tags keep their original meaning.
The 2026 counter includes the 12 distinct versions from the monorepo and
Core (`2026.2.1` through `2026.2.11` and `2026.4.1`). Core `2026.13.0` was
the first release under this numbering scheme.

Each adapter uses `YYYY.CORE.N` and starts its own counter at 1 on each
Core version. Component `2026.13.7` and Action `2026.13.2` both require the
digest of `2026.13.0`, even if an adapter ships the following year.

1. Check the next version in `check-core-version`. Add its own section to
   `CHANGELOG.md` before creating a protected tag on a reviewed
   commit from `master` in GitLab.
2. The tag pipeline checks the version, tests the code and smoke-tests the
   image. It promotes that exact manifest from `build-<pipeline ID>` to the
   version tag and records the image, digest and commit in the GitLab release.
   Branch builds stop after testing.
3. After publication, `notify-component` proposes the released digest. Retry
   the trigger or run `check-core-image` on component master to catch up.
4. In parallel with `notify-component`, [`sync-github`](#github-sync) pushes the
   default branch and the original tag to GitHub. GitHub Actions verifies the
   release commit, copies the published manifest to GHCR and checks its digest.
   The Action can adopt it after this step. Both registries must allow public pulls.

A component release triggers `tag-component-image` in Core. It verifies the
published commit and the pins in all templates before adding `gitlab-<version>`.
The Action uses `github-<version>` in GHCR. Aliases never require a rebuild.
Keep version and adapter tags in the registry cleanup policy.

## GitHub sync

After `publish-core-release`, `sync-github` pushes the current GitLab default branch and the
original tag together. If `master` has advanced, the tag still points to the
release commit. A conflicting tag or divergent GitHub branch blocks both
updates. Retry `sync-github` after resolving the conflict. If the GitHub
workflow fails, rerun it in GitHub Actions. Pushing an unchanged tag does not
trigger a new build.

### One-time setup

1. Protect release tags (for example, `20*`) in GitLab and allow only Maintainers
   to create them. Only tag commits that contain this pipeline.
2. Add a dedicated SSH deploy key with write access to the GitHub mirror.
3. Save its private key with a trailing newline as a protected GitLab CI/CD
   **File** variable named `GITHUB_DEPLOY_KEY`, scoped to `github-sync`.
4. Copy the full `github.com` Ed25519 line from [GitHub's SSH host keys](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints).
   Encode it as single-line Base64 and save it as `GITHUB_KNOWN_HOSTS_B64`
   in GitLab (protected, masked and hidden, scoped to `github-sync`).

### Report directory names

`build-report --report-name-format` accepts `job` (default), `datetime` and
`datetime-hash`. The latter uses `--upstream-sha` exactly as supplied and
falls back to a timestamp with a warning when the SHA is missing.
Use `ALLURE_REPORT_NAME_FORMAT` and `ALLURE_UPSTREAM_SHA` with the GitLab
and GitHub adapters. Timestamps in paths use UTC at generation time. The same report ID
in the same group reuses its URL. Dated snapshots keep the ID on line two
of the existing `.modified_at` marker so a rebuilt index preserves retries.
