from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from allure_history import comment_status, load_summary_statistic, slug, utc_timestamp
from ci_adapter import (
    PAGES_WORKTREE, PUBLIC_DIR, copy_public_dir, ensure_git_available, env_or, git,
    output_value, public_dir_path, report_command, report_group, report_name, require_env,
    results_dir_path, run_adapter, run_command, validate_runtime_commands as validate_core_commands,
)
from pages_publish import checkout_pages, commit_staged_pages, push_pages
from report_paths import public_report_url


JOB_ID_FILE = Path(".artifacts/jobid/jobid")
PR_MARKER = "<!-- github-allure-history-report -->"


def pages_branch() -> str:
    return env_or("PAGES_BRANCH", "gh-pages")


def repository_parts() -> tuple[str, str]:
    repository = require_env("GITHUB_REPOSITORY")
    if "/" not in repository:
        raise RuntimeError("GITHUB_REPOSITORY must have owner/name format")
    owner, name = repository.split("/", 1)
    if not owner or not name:
        raise RuntimeError("GITHUB_REPOSITORY must have owner/name format")
    return owner, name


def report_branch() -> str:
    return slug(env_or("GITHUB_HEAD_REF", env_or("GITHUB_REF_NAME", "detached")))


def job_id() -> str:
    configured = os.environ.get("ALLURE_HISTORY_JOB_ID", "").strip()
    if configured:
        return configured
    if JOB_ID_FILE.is_file():
        value = JOB_ID_FILE.read_text(encoding="utf-8").strip()
        if value:
            return value
    return require_env("GITHUB_RUN_ID")


def server_url() -> str:
    return env_or("GITHUB_SERVER_URL", "https://github.com").rstrip("/")


def repository_remote_url() -> str:
    parsed = urlparse(server_url())
    if not parsed.scheme or not parsed.netloc:
        raise RuntimeError("GITHUB_SERVER_URL must be an absolute URL")
    return "{}://x-access-token:{}@{}/{}.git".format(
        parsed.scheme,
        require_env("GITHUB_TOKEN"),
        parsed.netloc,
        require_env("GITHUB_REPOSITORY"),
    )


def default_pages_base_url() -> str:
    owner, repository = repository_parts()
    if repository.lower() == f"{owner.lower()}.github.io":
        return f"https://{owner}.github.io"
    return f"https://{owner}.github.io/{repository}"


def pages_base_url() -> str:
    value = os.environ.get("PAGES_BASE_URL_INPUT", "").strip()
    return value.rstrip("/") if value else default_pages_base_url()


def build_url() -> str:
    return "{}/{}/actions/runs/{}".format(
        server_url(),
        require_env("GITHUB_REPOSITORY"),
        require_env("GITHUB_RUN_ID"),
    )


def generator_version() -> str:
    configured = (
        os.environ.get("GITHUB_ALLURE_HISTORY_VERSION", "").strip()
        or os.environ.get("ALLURE_HISTORY_GENERATOR_VERSION", "").strip()
    )
    if configured:
        return configured

    action_ref = os.environ.get("GITHUB_ACTION_REF", "").strip()
    if action_ref:
        return action_ref

    workflow_ref = os.environ.get("GITHUB_WORKFLOW_REF", "").strip()
    if "@" in workflow_ref:
        return workflow_ref.rsplit("@", 1)[1]

    return env_or("GITHUB_REF_NAME", "unknown")


def generator_version_url() -> str:
    version = generator_version()
    if version and version != "unknown":
        return (
            "https://github.com/aleksandr-kotlyar/allure-history-github/releases/tag/"
            f"{quote(version, safe='')}"
        )
    return ""


def validate_runtime_commands() -> None:
    ensure_git_available()
    validate_core_commands()


def ensure_results_present() -> None:
    results_dir = results_dir_path()
    if results_dir.is_dir() and any(results_dir.iterdir()):
        return

    raise RuntimeError(
        "Missing Allure results. A previous job must upload allure-results/ as an artifact."
    )


def prepare_pages_worktree() -> None:
    checkout_pages(PAGES_WORKTREE, pages_branch(), repository_remote_url(), git)


def build_report(*, public_dir: Path | None = None, base_url: str = "", public_title: str = "",
                 skip_index: bool = False, snapshot_name: str = "") -> None:
    validate_runtime_commands()
    ensure_results_present()

    jid = job_id()
    run_command(report_command(
        provider="GitHub", ci_name="GitHub Actions", branch=report_branch(),
        job_id=jid, modified_at=env_or("ALLURE_UPSTREAM_CREATED_AT", "") or utc_timestamp(),
        base_url=base_url or pages_base_url(),
        build_url=env_or("ALLURE_HISTORY_BUILD_URL", "") or build_url(),
        build_name=env_or("ALLURE_HISTORY_BUILD_NAME", f"GitHub Actions Run {jid}"),
        version=generator_version(), version_url=generator_version_url(),
        public_dir=public_dir, public_title=public_title, skip_index=skip_index, snapshot_name=snapshot_name,
    ))


def publish_pages_worktree() -> None:
    branch = pages_branch()
    print(f"Publishing generated Pages tree to '{branch}'.")

    git("-C", str(PAGES_WORKTREE), "config", "user.name", "github-actions[bot]")
    git(
        "-C",
        str(PAGES_WORKTREE),
        "config",
        "user.email",
        "41898282+github-actions[bot]@users.noreply.github.com",
    )

    push_pages(
        PAGES_WORKTREE, branch, git, commit_pages, build_report,
        pause=lambda: run_command(["sleep", "2"]),
    )
    copy_public_dir()


def commit_pages() -> bool:
    git("-C", str(PAGES_WORKTREE), "add", "public")

    return commit_staged_pages(
        PAGES_WORKTREE, git,
        lambda: f"Publish Allure report for run {require_env('GITHUB_RUN_ID')} [skip ci]",
    )


def report_url() -> str:
    return output_value("report_url") or public_report_url(
        pages_base_url(), report_group(report_branch()), report_name(job_id()),
    )


def summary_path() -> Path:
    snapshot = output_value("snapshot_dir")
    report = Path(snapshot) if snapshot else public_dir_path() / report_group(report_branch()) / report_name(job_id())
    return report / "widgets" / "summary.json"


def render_comment_body(url: str, statistic: dict[str, int]) -> str:
    failed = statistic["failed"]
    broken = statistic["broken"]
    total = statistic["total"]
    total_issues = failed + broken
    categories_url = f"{url}#categories"

    if total_issues > 0:
        return (
            f"{PR_MARKER}\n"
            "> [!CAUTION]\n"
            "> **FAILED** - "
            f"[Allure report {total_issues} issues]({categories_url}) "
            f"(failed {failed}, broken {broken}) - {total} total"
        )

    status = comment_status(statistic)
    if status != "PASSED":
        return (
            f"{PR_MARKER}\n"
            "> [!NOTE]\n"
            f"> **{status}** - [Allure report]({url}) - {total} total"
        )

    return (
        f"{PR_MARKER}\n"
        "> [!TIP]\n"
        f"> **PASSED** - [Allure report]({url}) - {total} total"
    )


def github_api_request(
    method: str,
    url: str,
    token: str,
    *,
    body: dict[str, str] | None = None,
) -> tuple[int, object | None]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "allure-history-github",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"

    request = Request(url, headers=headers, data=data, method=method)

    try:
        with urlopen(request, timeout=30) as response:
            raw = response.read()
            if raw:
                return response.status, json.loads(raw)
            return response.status, None
    except HTTPError as error:
        raw = error.read()
        try:
            payload = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            payload = raw.decode("utf-8") if raw else None
        return error.code, payload
    except URLError:
        return 0, None


def find_existing_comment(comments: object) -> str:
    if not isinstance(comments, list):
        return ""
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        if PR_MARKER in str(comment.get("body", "")):
            return str(comment.get("id", ""))
    return ""


def comment_pr() -> None:
    print(
        "PR comment: "
        f"ALLURE_HISTORY_COMMENT_PR={env_or('ALLURE_HISTORY_COMMENT_PR', 'unset')}, "
        f"GITHUB_PR_NUMBER={env_or('GITHUB_PR_NUMBER', 'unset')}"
    )

    if env_or("ALLURE_HISTORY_COMMENT_PR", "false") != "true":
        print("PR comment: skipping because ALLURE_HISTORY_COMMENT_PR is not 'true'.")
        return

    issue_number = os.environ.get("GITHUB_PR_NUMBER", "").strip()
    if not issue_number:
        print("PR comment: skipping because no pull request number was provided.")
        return

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        print("PR comment: skipping because GITHUB_TOKEN is not set.")
        return

    statistic = load_summary_statistic(summary_path())
    body = render_comment_body(report_url(), statistic)
    api_url = env_or("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    repository = require_env("GITHUB_REPOSITORY")
    comments_url = f"{api_url}/repos/{repository}/issues/{issue_number}/comments"

    page = 1
    while True:
        query = "?per_page=100" + (f"&page={page}" if page > 1 else "")
        _, comments = github_api_request("GET", comments_url + query, token)
        existing_comment_id = find_existing_comment(comments)
        if existing_comment_id or not isinstance(comments, list) or len(comments) < 100:
            break
        page += 1

    if existing_comment_id:
        print(f"PR comment: updating comment {existing_comment_id}...")
        status, _ = github_api_request(
            "PATCH",
            f"{api_url}/repos/{repository}/issues/comments/{existing_comment_id}",
            token,
            body={"body": body},
        )
        print(f"PR comment: HTTP {status:03d}")
        if status == 200:
            return
        print("PR comment: update failed; falling back to creating a new comment.")

    print("PR comment: creating new comment...")
    status, _ = github_api_request("POST", comments_url, token, body={"body": body})
    print(f"PR comment: HTTP {status:03d}")
    if status != 201:
        raise RuntimeError(f"Failed to create GitHub PR comment (HTTP {status:03d})")


def write_outputs(public_dir: Path = PUBLIC_DIR) -> None:
    output = os.environ.get("GITHUB_OUTPUT", "")
    if output:
        url = report_url()
        if "\n" in url or "\r" in url:
            raise RuntimeError("Report URL must be a single line")
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write(f"report-url={url}\npublic-dir={public_dir}\n")


def publish_job() -> None:
    print("Starting GitHub Allure History publish job.")
    validate_runtime_commands()
    ensure_results_present()
    prepare_pages_worktree()
    build_report()
    publish_pages_worktree()
    write_outputs()
    comment_pr()


def main(argv: list[str] | None = None) -> int:
    return run_adapter(argv, "GitHub adapter helpers for publishing Core Allure History reports.", {
        "prepare-pages-worktree": prepare_pages_worktree,
        "build-report": build_report,
        "publish-pages-worktree": publish_pages_worktree,
        "comment-pr": comment_pr,
        "publish-job": publish_job,
    })


if __name__ == "__main__":
    raise SystemExit(main())
