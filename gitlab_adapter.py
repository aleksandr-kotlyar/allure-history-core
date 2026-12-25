from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from allure_history import comment_status, http_base_url, load_summary_statistic, utc_timestamp
from ci_adapter import (
    OUTPUT_FILE, PAGES_WORKTREE, copy_public_dir, ensure_git_available, env_or, git,
    output_data, output_value, report_command, report_group, report_name, require_env,
    results_dir_path, run_adapter, run_command, validate_runtime_commands,
)
from pages_publish import checkout_pages, commit_staged_pages, push_pages
from report_paths import public_report_url


DOTENV_FILE = Path("allure-history.env")
MR_MARKER = "allure-history-report"


def pages_branch() -> str:
    return env_or("PAGES_BRANCH", "gl-pages")


def report_branch() -> str:
    return env_or("CI_COMMIT_REF_SLUG", "detached")


def job_id() -> str:
    jobid_file = Path("jobid")
    if jobid_file.is_file():
        value = jobid_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    return require_env("CI_JOB_ID")


def modified_at() -> str:
    return (
        os.environ.get("ALLURE_UPSTREAM_CREATED_AT", "").strip()
        or os.environ.get("CI_PIPELINE_CREATED_AT", "").strip()
        or os.environ.get("CI_JOB_STARTED_AT", "").strip()
        or utc_timestamp()
    )


def image_tag() -> str:
    return (
        os.environ.get("ALLURE_HISTORY_IMAGE_TAG", "").strip()
        or os.environ.get("COMPONENT_VERSION", "").strip()
        or os.environ.get("COMPONENT_REFERENCE", "").strip()
    )


def component_version() -> str:
    return (
        os.environ.get("GITLAB_ALLURE_HISTORY_VERSION", "").strip()
        or os.environ.get("ALLURE_HISTORY_GENERATOR_VERSION", "").strip()
        or image_tag()
        or "unknown"
    )


def validate_image_tag_if_configured() -> None:
    if "ALLURE_HISTORY_IMAGE_TAG" not in os.environ:
        return

    if os.environ.get("ALLURE_HISTORY_IMAGE_TAG", "").strip():
        return

    raise RuntimeError(
        "ALLURE_HISTORY_IMAGE_TAG is empty. Provide a tagged component reference "
        "(for example @2026.x.y), or set the runtime image tag explicitly."
    )


def ensure_publish_runtime_available() -> None:
    ensure_git_available()
    validate_runtime_commands()
    validate_image_tag_if_configured()


def dependencies_dir() -> Path:
    return Path(env_or("ALLURE_HISTORY_DEPENDENCIES_DIR", "."))


def copy_dependency_artifacts(job_names: tuple[str, ...]) -> None:
    base_dir = dependencies_dir()
    copied = False

    for job_name in job_names:
        source = base_dir / job_name / "allure-results"
        if not source.is_dir():
            continue
        destination = results_dir_path()
        destination.mkdir(parents=True, exist_ok=True)
        for entry in source.iterdir():
            target = destination / entry.name
            if target.exists():
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            if entry.is_dir():
                shutil.copytree(entry, target)
            else:
                shutil.copy2(entry, target)
        copied = True

    if copied:
        print("Copied combined allure-results from dependency artifacts.")


def ensure_results_present() -> None:
    results_dir = results_dir_path()
    if results_dir.is_dir() and any(results_dir.iterdir()):
        return

    copy_dependency_artifacts(("test_gate", "test_demo", "consumer_contract"))
    if results_dir.is_dir() and any(results_dir.iterdir()):
        return

    raise RuntimeError(
        "Missing Allure results. At least one earlier job must upload "
        "allure-results/ as an artifact."
    )


def write_dotenv() -> None:
    """Expose only the publication result, never the CI environment or local paths."""
    data = output_data()
    fields = {"ALLURE_REPORT_URL": "report_url", "ALLURE_REPORT_ID": "report_id",
              "ALLURE_REPORT_GROUP": "group_path"}
    lines = []
    for name, key in fields.items():
        value = data.get(key)
        if not isinstance(value, str) or not value or len(value.splitlines()) != 1 or value != value.strip():
            raise RuntimeError(f"Invalid publication field: {key}")
        lines.append(f"{name}={value}\n")
    http_base_url(data["report_url"])
    with DOTENV_FILE.open("x", encoding="utf-8") as output:
        output.writelines(lines)


def summary_path() -> Path:
    report = Path(output_value("snapshot_dir") or report_name(job_id()))
    return report / "widgets" / "summary.json"


def report_url() -> str:
    return output_value("report_url") or public_report_url(
        require_env("CI_PAGES_URL"), report_group(report_branch()), report_name(job_id()),
    )


def prepare_pages_worktree() -> None:
    ensure_git_available()
    checkout_pages(PAGES_WORKTREE, pages_branch(), require_env("CI_REPOSITORY_URL"), git)


def build_report(*, public_dir: Path | None = None, base_url: str = "", public_title: str = "",
                 skip_index: bool = False, snapshot_name: str = "") -> None:
    validate_runtime_commands()
    jid = job_id()
    ensure_results_present()
    command = report_command(
        provider="GitLab", ci_name="GitLab CI", branch=report_branch(),
        job_id=jid, modified_at=modified_at(), base_url=base_url or require_env("CI_PAGES_URL"),
        build_url=env_or("ALLURE_HISTORY_BUILD_URL", "") or require_env("CI_PIPELINE_URL"),
        build_name=env_or("ALLURE_HISTORY_BUILD_NAME", f"GitLab Job Run {jid}"),
        version=component_version(),
        version_url="https://gitlab.com/explore/catalog/aleksandr-kotlyar/allure-history-gitlab",
        public_dir=public_dir, public_title=public_title, skip_index=skip_index, snapshot_name=snapshot_name,
    )
    run_command(command)


def publish_pages_worktree() -> None:
    token = require_env("GIT_PUSH_TOKEN")
    host = require_env("CI_SERVER_HOST")
    project = require_env("CI_PROJECT_PATH")

    branch = pages_branch()
    print(f"Publishing generated Pages tree to '{branch}'.")

    git("-C", str(PAGES_WORKTREE), "config", "user.name", "GitLab Runner")
    git(
        "-C",
        str(PAGES_WORKTREE),
        "config",
        "user.email",
        env_or("GITLAB_USER_EMAIL", "gitlab-ci@example.invalid"),
    )
    git(
        "-C",
        str(PAGES_WORKTREE),
        "remote",
        "set-url",
        "origin",
        f"https://oauth2:{token}@{host}/{project}.git",
    )

    push_pages(
        PAGES_WORKTREE, branch, git, commit_pages, build_report,
        pause=lambda: run_command(["sleep", "2"]),
        push_options=("-o", "ci.skip"),
    )
    copy_public_dir()


def commit_pages() -> bool:
    pages_ci = PAGES_WORKTREE / ".gitlab-ci.yml"
    if pages_ci.exists():
        pages_ci.unlink()

    git("-C", str(PAGES_WORKTREE), "add", "public")
    git("-C", str(PAGES_WORKTREE), "rm", "-f", "--ignore-unmatch", ".gitlab-ci.yml")

    return commit_staged_pages(
        PAGES_WORKTREE, git,
        lambda: f"Publish Allure report for pipeline {require_env('CI_PIPELINE_ID')} [skip ci]",
    )


def render_comment_body(url: str, statistic: dict[str, int]) -> str:
    failed = statistic["failed"]
    broken = statistic["broken"]
    total = statistic["total"]
    total_issues = failed + broken
    categories_url = f"{url}#categories"

    if total_issues > 0:
        return (
            "> [!caution]\n"
            "> \U0001f534 **FAILED** \u00b7 "
            f"[Allure report {total_issues} issues]({categories_url}) "
            f"(failed {failed}, broken {broken}) \u00b7 {total} total"
        )

    status = comment_status(statistic)
    if status != "PASSED":
        return (
            "> [!NOTE]\n"
            f"> **{status}** - [Allure report]({url}) - {total} total"
        )

    return (
        "> [!tip]\n"
        "> \U0001f7e2 **PASSED** \u00b7 "
        f"[Allure report]({url}) \u00b7 {total} total"
    )


def gitlab_api_request(
    method: str,
    url: str,
    token: str,
    *,
    body: str | None = None,
) -> tuple[int, object | None]:
    headers = {
        "Accept": "application/json",
        "PRIVATE-TOKEN": token,
        "User-Agent": "allure-history-core-gitlab-adapter",
    }
    data = None
    if body is not None:
        payload = urlencode({"body": body}).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        data = payload

    request = Request(url, headers=headers, data=data, method=method)

    try:
        with urlopen(request, timeout=30) as response:
            content_type = response.headers.get("Content-Type", "")
            raw = response.read()
            if "application/json" in content_type and raw:
                return response.status, json.loads(raw)
            return response.status, raw.decode("utf-8") if raw else None
    except HTTPError as error:
        raw = error.read()
        try:
            payload = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            payload = raw.decode("utf-8") if raw else None
        return error.code, payload
    except URLError:
        return 0, None


def find_existing_note(notes: object, current_user_id: str, report: str = "") -> str:
    if not isinstance(notes, list):
        return "NONE"

    namespace = report.rstrip("/").rpartition("/")[0]
    for note in notes:
        if not isinstance(note, dict) or note.get("system") or str(note.get("author", {}).get("id")) != current_user_id:
            continue
        body = str(note.get("body", ""))
        if "[Allure report" not in body and MR_MARKER not in body:
            continue
        # Both job and timestamp URLs end in a single snapshot segment.
        url = body.partition("[Allure report")[2].partition("](")[2].partition(")")[0].partition("#")[0]
        if not report or url.rstrip("/").rpartition("/")[0] == namespace:
            return f"OWN:{note['id']}"
    return "NONE"


def comment_mr() -> None:
    print(
        "MR comment: "
        f"ALLURE_HISTORY_COMMENT_MR={env_or('ALLURE_HISTORY_COMMENT_MR', 'unset')}, "
        f"CI_MERGE_REQUEST_IID={env_or('CI_MERGE_REQUEST_IID', 'unset')}"
    )

    if env_or("ALLURE_HISTORY_COMMENT_MR", "false") != "true":
        print("MR comment: skipping — ALLURE_HISTORY_COMMENT_MR is not 'true'.")
        return

    if not os.environ.get("CI_MERGE_REQUEST_IID", "").strip():
        print("MR comment: skipping — not in a merge request pipeline.")
        return

    token = os.environ.get("ALLURE_HISTORY_TOKEN", "").strip()
    if not token:
        print(
            'MR comment: skipping — ALLURE_HISTORY_TOKEN with "developer" role and "api" scope is not set.'
        )
        return

    statistic = load_summary_statistic(summary_path())
    report = report_url()
    body = render_comment_body(report, statistic)

    user_status, user_data = gitlab_api_request(
        "GET",
        f"{require_env('CI_API_V4_URL')}/user",
        token,
    )
    if user_status != 200 or not isinstance(user_data, dict):
        print("MR comment: failed to authenticate with ALLURE_HISTORY_TOKEN. Skipping MR comment.")
        return

    current_user_id = str(user_data.get("id", "")).strip()
    if not current_user_id:
        print("MR comment: failed to authenticate with ALLURE_HISTORY_TOKEN. Skipping MR comment.")
        return
    print(f"MR comment: authenticated as user id {current_user_id}")

    note_base_url = (
        f"{require_env('CI_API_V4_URL')}/projects/{require_env('CI_PROJECT_ID')}"
        f"/merge_requests/{require_env('CI_MERGE_REQUEST_IID')}/notes"
    )
    page = 1
    per_page = 100
    existing_note_id = ""
    while True:
        url = f"{note_base_url}?sort=desc&per_page={per_page}&page={page}"
        status, notes = gitlab_api_request("GET", url, token)
        if status != 200 or not isinstance(notes, list):
            print(f"MR comment: could not read notes page {page} (HTTP {status:03d}). Skipping comment.")
            return
        match = find_existing_note(notes, current_user_id, report)
        if match.startswith("OWN:"):
            existing_note_id = match.removeprefix("OWN:")
            break
        if len(notes) < per_page:
            break
        page += 1

    if existing_note_id:
        print(f"MR comment: updating note {existing_note_id}...")
        status, _ = gitlab_api_request(
            "PUT",
            f"{note_base_url}/{existing_note_id}",
            token,
            body=body,
        )
        print(f"MR comment: HTTP {status:03d}")
        if status == 200:
            return
        if status == 403:
            print("MR comment: note cannot be updated (HTTP 403). Falling back to creating a new note.")
        elif status == 404:
            print("MR comment: note no longer exists (HTTP 404). Falling back to creating a new note.")
        else:
            print(f"MR comment: update failed (HTTP {status:03d}), falling back to creating a new note.")

    print("MR comment: creating new note...")
    status, _ = gitlab_api_request("POST", note_base_url, token, body=body)
    print(f"MR comment: HTTP {status:03d}")
    if status == 403:
        print(
            "MR comment: HTTP 403. ALLURE_HISTORY_TOKEN is authenticated but not allowed to create MR notes. "
            "Check api scope, project role, protected variables, and project access."
        )
    elif status == 401:
        print("MR comment: HTTP 401. ALLURE_HISTORY_TOKEN is not valid. Check the token value and its api scope.")
    elif status == 0:
        print("MR comment: HTTP 000. Network error reaching GitLab API. Check CI/CD network settings.")


def prepare_publication() -> None:
    DOTENV_FILE.unlink(missing_ok=True)
    # Trimming would silently select a different history and lock.
    group = os.environ.get("ALLURE_HISTORY_GROUP_PATH", "")
    if group != group.strip():
        raise ValueError("group-path must not start or end with whitespace")


def publish_job() -> None:
    prepare_publication()
    print("Starting Allure History GitLab publish job.")
    ensure_publish_runtime_available()
    prepare_pages_worktree()
    build_report()
    publish_pages_worktree()
    comment_mr()
    write_dotenv()


def main(argv: list[str] | None = None) -> int:
    return run_adapter(argv, "GitLab adapter helpers for publishing Allure History Core reports.", {
        "prepare-pages-worktree": prepare_pages_worktree,
        "build-report": build_report,
        "publish-pages-worktree": publish_pages_worktree,
        "comment-mr": comment_mr,
        "publish-job": publish_job,
    })


if __name__ == "__main__":
    raise SystemExit(main())
