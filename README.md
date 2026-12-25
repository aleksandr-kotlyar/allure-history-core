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

`--reports-to-keep` (`REPORTS_TO_KEEP` in CI) defaults to 30 snapshots per group.
Set it to `0` to keep all snapshots, for example when a scheduled job handles
cleanup. History and indexes still update, and retries can still replace the
same snapshot. Negative values are rejected.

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

With a positive limit, local and Git-backed publications retain jobs by
report time, breaking ties by numeric job ID and folder name. A late job
that would immediately expire fails before replacing a snapshot or group
history. Incremental S3 publication keeps its existing numeric ID window.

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
control characters. Report/service names are reserved as group segments:
`job_*`, timestamp-shaped `YYYY-MM-DD_HH-MM-SS`, `history`, `.history`, `latest`,
`widgets`, `data`, `index.html`, and `.modified_at`. A group cannot pass through
an existing report, file, or symlink.

The CI adapters accept `ALLURE_HISTORY_GROUP_PATH`. Their GitLab component,
GitHub action, and reusable workflow expose it as `group-path`. Use CI variables
in GitLab and expressions such as `${{ github.event.repository.name }}` in
GitHub; no separate tree schema is required. The same generated tree can be
uploaded to storage and indexed by the existing S3 navigation command.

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

The explicit root can have any name. Groups can be nested to any depth, including
`{environment}/{project}/{namespace}/{YYYY-MM-DD_HH-MM-SS}/`. Both `history/` and
`.history/` are hidden. Reports are recognised by `job_NNN`, timestamp names,
`widgets/summary.json`, or an index with `widgets/` or `data/`. Indexing stops at
the report boundary even if summary JSON is missing or malformed. Symbolic links
are not followed. `build-report` keeps its default layout unless `--group-path`
is supplied; retention is scoped to the selected group.

Sorting uses `.modified_at`, the timestamp folder name, or summary start time;
numeric jobs retain their ID fallback. Filesystem download times do not decide
which report is latest. Reports without usable time metadata display `n/a`.
`ALLURE_HISTORY_SHOW_INTRO=false` removes the entire project-summary banner;
`ALLURE_HISTORY_SHOW_FOOTER=false` remains the existing footer switch. Both
default to visible in the legacy Pages flow. License notices remain in source.

## Publishing reports to S3

The Core image includes boto3 and
[s5cmd 2.4.2](https://github.com/terryrankine/s5cmd/releases/tag/v2.4.2)
for Linux amd64 and arm64. GitLab and GitHub runners need no separate
installation. If you build your own image, include this version of
`s5cmd` on `PATH` for `publish-job`.

`publish-job` uses S3 as the persistent backend for the complete report cycle:
restore the current group's history, generate a new report through Core, apply
per-group retention, upload the report/history, update navigation along that
group's path, then prune expired reports. GitLab/GitHub metadata, optional MR/PR
comments, and GitHub outputs come from the same CI adapters as the git-backed
publisher. No storage branch, Git push token, or Pages deployment is needed.

```bash
ALLURE_HISTORY_GROUP_PATH="$QA_ENV/$CI_PROJECT_NAME/$NAMESPACE" \
REPORTS_TO_KEEP=30 \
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

The default workspace is `allure-s3/public`; it must be empty before publication.
It contains the new report, current history and a sparse navigation tree, rather
than a complete copy suitable for deployment elsewhere. Listings use
`Delimiter=/`. Recursive object listings are limited to the current history,
the snapshot being retried and expired snapshots. Retained reports and
unrelated files are preserved.

S3 publication starts with the target group. Once registered, the group can
publish new snapshots and retries without reading or writing ancestor indexes
or listing siblings. Different groups can publish in parallel. Only first-time
registration walks the parent chain and builds links to the group and its
stable `latest/` redirect. Run `refresh-gui` to repair missing parents or
update older parent pages that still display report dates.

The group index embeds a non-executable JSON block (`script#allure-navigation`)
with the latest report, modification time and direct report rows. Parent
listings use directory names and stable links. Older neighbouring pages can
still use `.allure-history-navigation.json` during registration.

For the current group, Core matches cached rows against a live listing and
reads individual reports only for new or invalid rows. The first publication
without a usable index discovers the reports once. Replacing a snapshot
invalidates its row before upload so an interrupted retry cannot preserve
stale statistics. After editing files inside an indexed report outside Core,
run `refresh-gui` before the next publication. The parent listing cannot
detect changes inside an existing prefix.

Core migrates a page when it writes that page. It verifies the uploaded HTML
before deleting a recognised legacy JSON file with its original ETag.
Existing neighbouring pages are left alone. New pages need no separate JSON.

Core sends explicit file lists to `s5cmd run` for batch uploads of report
assets and history, history downloads and backups before a retry. Each
batch uses the endpoint, region and credentials resolved by boto3. Core
uploads the report entry page only after all assets succeed.

Boto3 handles single files, navigation, conditional writes, locks, rollback
and deletion. Expired data is removed only after publication succeeds.
With a positive limit, S3 sorts job IDs numerically (ties by
folder name) and rejects a new ID outside that window before generation.
`REPORTS_TO_KEEP=0` disables the window. Changing `group-path` creates a new
group and preserves existing groups.

Publication requires a **dedicated non-root prefix**, exclusively owned by this
tree. Do not choose a prefix containing unrelated storage, or use overlapping
prefixes for independent publishers. All jobs must use the same archive root.
Use leaf groups so that one group's reports never share a directory with
another group's navigation. AWS credentials, endpoint and addressing-style
configuration use the standard boto3 chain.

**Upgrading from prefix-wide locking:** drain existing jobs and upgrade all
publishers and navigation jobs for that prefix together. Older clients do
not check group locks. Reserve `.allure-history-locks/` at the archive root.

- `publish-job` locks `.allure-history-locks/groups/<full-group-path>`
  before reading history and holds it through upload, pruning or recovery.
- New groups generate and upload reports and history in parallel. Only
  registration takes `.allure-history-locks/parents` to read the current
  parent listings and publish navigation. It skips groups still uploading
  their first report. A partial group briefly takes the same lock to check
  for a previous repair before generation. A failed registration can be
  retried with the same job ID in a clean workspace.
- Navigation publish and rollback take `.allure-history-index.lock` and
  wait for active groups to finish. A report job checks this lock after
  acquiring its group lock and backs off if maintenance is running.

A busy lock is retried once per second for up to 300 seconds by default.
Set `ALLURE_HISTORY_S3_LOCK_TIMEOUT` to a whole number of seconds in the job
environment to change the wait. Use `0` for a single attempt. A timeout fails
the waiting job and leaves the current publisher's lock intact. Once the lock is
acquired, `publish-job` reads the latest history. A saved navigation plan still
needs to match the current tree.

When replacing an existing snapshot, the publisher downloads the files it will
overwrite to temporary storage. If a snapshot upload fails, it restores those
files and removes new ones while holding the group lock. A killed process or
a second failure during recovery can still require a retry.

S3 publication is atomic per object, not per report tree. A failed transfer can
leave partial new report files; old report retention and history are not advanced
when snapshot upload fails. Until its entry page is present, a new job prefix
is excluded from navigation and retention. A failed job can be retried with the same ID
in a clean local workspace. Keep snapshot IDs unique across jobs/projects sharing
a group. Stop other publishers before inspecting a lock left by a killed job.
The navigation rollback command below restores navigation only, not report data
or retention deletions.

The GitLab `allure-history-s3` component and GitHub `s3` action expose this flow.
The separate `allure-history-s3-index` component and `s3-index` action manage
navigation for reports produced elsewhere.

Refresh GUI throughout an existing archive explicitly, for example after changing
its appearance or importing reports outside the publisher:

```bash
allure-history-s3-refresh-gui \
  --s3-uri s3://reports/team/project \
  --public-url https://reports.example.test/team/project \
  --output-dir allure-gui-refresh
```

This separate script prepares and publishes all navigation HTML and latest-report
pointers, without transferring report bodies or history. It keeps a preview,
exact plan and backups in `allure-gui-refresh`; retain the entire directory for
`allure-history-s3 rollback --plan allure-gui-refresh/plan.json`. For preview and
review before writing, use the separate `index` and `publish` commands below.

## Existing reports in S3

The `allure-history-s3` adapter handles S3 I/O; the index generator stays local.
It uses boto3's normal AWS credential/configuration chain, including profiles,
workload identity and `AWS_ENDPOINT_URL_S3` for compatible endpoints.

Prepare a preview, a navigation change plan and backups without writing to S3.

```bash
ALLURE_HISTORY_SHOW_FOOTER=false allure-history-s3 index \
  --s3-uri s3://reports/team/project \
  --public-url https://reports.example.test/team/project \
  --public-title "Project reports" \
  --output-dir allure-navigation
```

`--public-url` must correspond to the selected S3 prefix; it need not resemble
the bucket address. Bucket-root indexing is supported without bucket-wide
synchronisation or deletion. Prefer a dedicated prefix when a smaller scope is
sufficient. All publishers of the same navigation tree must use the same prefix.
The S3 adapter hides the intro by default; the existing environment switch can
enable it explicitly.

Paths are existing object keys, not a template to expand. The adapter discovers
groups recursively and stops at each report; environment, project, namespace,
branch and report naming are not prescribed. Existing URLs remain unchanged.
For example, both `dev/main/job_123/` and
`dev/project/namespace/2026-10-26_09-00-00/` can live below the selected root.
Unknown report names need the usual Allure `index.html` and `widgets/` or `data/`
markers. Renaming reports or generating new reports into a custom layout is a
separate operation, outside this navigation command.

The credential chain and endpoint settings are the standard
[boto3 configuration](https://docs.aws.amazon.com/boto3/latest/guide/credentials.html).
Use `AWS_ENDPOINT_URL_S3` or a shared AWS config for an S3-compatible endpoint.
For an endpoint requiring path-style addressing, the shared config can contain:

```ini
[default]
s3 =
    addressing_style = path
```

The public URL is independently configured because a CDN, reverse proxy or
static website address can differ from the S3 API endpoint. The browser only
needs access to the public reports; AWS credentials stay in the publishing job.

Only the object listing, summaries, time metadata, and navigation objects being
replaced are downloaded. Original report HTML, attachments, executor files, and
history are never downloaded or uploaded. Missing summary data stays `n/a`.
The adapter keeps neighbouring projects, namespaces, and empty indexed groups.
For unnamed-time reports it falls back to the actual S3 index object's
LastModified time, never the local fetch time.

Review `allure-navigation/public/index.html` and `plan.json`. Preserve the whole
directory as the rollback artifact. Regenerate version 1 plans before publishing.
Rollback still accepts version 1 artifacts. These are separate, explicit write commands:

```bash
allure-history-s3 publish --plan allure-navigation/plan.json
allure-history-s3 rollback --plan allure-navigation/plan.json
```

Publication validates all listed keys and ETags, then conditionally writes
the planned pages and removes verified legacy JSON files. Keep the progress
file (`plan.*.jsonl`) alongside `plan.json` until the command finishes.
Ordinary plans use version 2 (3 during an interrupted run). Plans that retire
legacy JSON use version 4 (5 during an interrupted run) so older tools reject
them before making changes. Use the same tool version for rollback. Core
checks for changed sources after active report jobs finish. If the source
changed, create a new preview.
New HTML uses `text/html; charset=utf-8` and `Cache-Control: no-cache`.

Before rollback, stop automatic GUI publication and download the complete
artifact from the publishing job, including partial failures. Rollback restores
previous HTML, legacy JSON and their HTTP metadata. It deletes only new objects
from that plan. It refuses to overwrite navigation changed by another publisher.
It can recover a partial upload or a lost upload response. Git revert alone does
not restore S3 objects. No `sync --delete` is used.

The endpoint must enforce conditional PUT/DELETE (`If-Match`/`If-None-Match`);
unsupported operations fail without an unconditional fallback. Publication is
atomic per object, not across the entire navigation tree. Raw report publishers
can add reports during publication; refresh navigation again after such runs.
Use bucket-policy access: per-object ACLs, tags, encryption overrides and object
lock settings are not preserved by the rollback artifact. Object modification
times/version IDs naturally change when HTML is restored. A killed process can
leave a lock at the archive root or under `.allure-history-locks/`. Inspect
the plan and confirm no publisher is running before manually removing
that exact lock. No automatic expiry takeover
is attempted. Never include the rollback artifact under the indexed S3 prefix.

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
Core (`2026.2.1` through `2026.2.11` and `2026.4.1`). The next is `2026.13.0`.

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
