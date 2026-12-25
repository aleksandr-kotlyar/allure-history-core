"""Runtime and CLI shared by the GitHub and GitLab adapters."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from pages_publish import copy_public_tree
from prune_reports import DEFAULT_REPORTS_TO_KEEP
from report_paths import path_segment, report_group_path


PAGES_WORKTREE = Path("pages-worktree")
PAGES_PUBLIC_DIR = PAGES_WORKTREE / "public"
PUBLIC_DIR = Path("public")
RESULTS_DIR = Path("allure-results")
OUTPUT_FILE = Path("allure-history-output.json")


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def env_or(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def report_env() -> str:
    return env_or("ENV", "dev")


def output_file_path() -> Path:
    return Path(env_or("ALLURE_HISTORY_OUTPUT_FILE", str(OUTPUT_FILE)))


def results_dir_path() -> Path:
    return Path(env_or("ALLURE_HISTORY_RESULTS_DIR", str(RESULTS_DIR)))


def public_dir_path() -> Path:
    return Path(env_or("ALLURE_HISTORY_PUBLIC_DIR", str(PAGES_PUBLIC_DIR)))


def output_data() -> dict[str, object]:
    try:
        data = json.loads(output_file_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def output_value(key: str) -> str:
    value = output_data().get(key)
    return value if isinstance(value, str) else ""


def report_group(branch: str) -> Path:
    return report_group_path(os.environ.get("ALLURE_HISTORY_GROUP_PATH", ""), report_env(), branch)


def report_name(job_id: str) -> str:
    return "job_" + path_segment(job_id, "report ID")


def copy_public_dir() -> None:
    copy_public_tree(public_dir_path(), PUBLIC_DIR)


def require_command(command: str, message: str) -> None:
    if shutil.which(command):
        return
    raise RuntimeError(message)


def validate_runtime_commands() -> None:
    require_command(
        "python3",
        "Missing python3 in the core runtime image. "
        "Use the default core image or provide python3 in your custom image.",
    )
    require_command(
        "allure-history",
        "Missing allure-history command in the core runtime image. "
        "Use the default core image or provide the wrapper entrypoint in your custom image.",
    )
    require_command(
        "allure",
        "Missing allure command in the core runtime image. "
        "Use the default core image or provide Allure commandline in your custom image.",
    )


def ensure_git_available() -> None:
    require_command(
        "git",
        "Missing git in the core runtime image. "
        "Use the default core image or provide git in your custom image.",
    )


def run_command(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=check, text=True)


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run_command(["git", *args], check=check)


def report_command(
    *, provider: str, ci_name: str, branch: str, job_id: str, modified_at: str,
    base_url: str, build_url: str, build_name: str, version: str, version_url: str,
    public_dir: Path | None, public_title: str, skip_index: bool, snapshot_name: str = "",
) -> list[str]:
    group = report_group(branch)
    print(f"Building Allure report for group '{group.as_posix()}', job '{job_id}'.")
    ci_type = provider.lower()
    generator = f"allure-history-{ci_type}"
    command = [
        "allure-history", "build-report",
        "--results-dir", str(results_dir_path()),
        "--public-dir", str(public_dir if public_dir is not None else public_dir_path()),
        "--environment", report_env(),
        "--branch", branch,
        "--report-id", job_id,
        "--pages-base-url", base_url,
        "--ci-name", ci_name,
        "--ci-type", ci_type,
        "--build-url", build_url,
        "--build-name", build_name,
        "--modified-at", modified_at,
        "--reports-to-keep", "0" if skip_index else env_or("REPORTS_TO_KEEP", str(DEFAULT_REPORTS_TO_KEEP)),
        "--public-title", public_title or generator,
        "--publisher-title", f"Allure History {provider}",
        "--pages-name", f"{provider} Pages",
        "--generator-name", generator,
        "--generator-url", f"https://{ci_type}.com/aleksandr-kotlyar/{generator}",
        "--generator-version", version,
    ]
    if version_url:
        command.extend(["--generator-version-url", version_url])
    command.extend(["--output-file", str(output_file_path())])
    if os.environ.get("ALLURE_HISTORY_GROUP_PATH"):
        command.extend(["--group-path", group.as_posix()])
    if skip_index:
        command.append("--skip-index")
    if snapshot_name:
        command.extend(["--snapshot-name", snapshot_name])
    elif not skip_index and os.environ.get("ALLURE_REPORT_NAME_FORMAT"):
        command.extend(["--report-name-format", os.environ["ALLURE_REPORT_NAME_FORMAT"],
                        "--upstream-sha", os.environ.get("ALLURE_UPSTREAM_SHA", "")])
    return command


def run_adapter(argv: list[str] | None, description: str, commands: dict[str, Callable[[], None]]) -> int:
    parser = argparse.ArgumentParser(description=description)
    subcommands = parser.add_subparsers(dest="command", required=True)
    for name in commands:
        subcommands.add_parser(name)
    args = parser.parse_args(argv)
    try:
        commands[args.command]()
    except subprocess.CalledProcessError as error:
        print(f"{error.cmd[0]} exited with status {error.returncode}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0
