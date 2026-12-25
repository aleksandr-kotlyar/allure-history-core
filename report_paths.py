import re
import sys
from datetime import UTC, datetime
from time import sleep
from pathlib import Path
from urllib.parse import quote


DATED_REPORT = re.compile(r"(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})(?:-[a-fA-F0-9]+)?")


def report_timestamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d_%H-%M-%S")


def select_report_name(report_id, fmt, sha, occupied, previous_id):
    """Call under the namespace lock. A retry takes precedence over a format change."""
    job = "job_" + path_segment(report_id, "report ID")
    if fmt not in ("job", "datetime", "datetime-hash"):
        raise ValueError(f"Unknown report name format: {fmt}")
    if job in occupied:
        return job
    for name in occupied:
        if DATED_REPORT.fullmatch(name) and previous_id(name) == report_id:
            return name
    if fmt == "job":
        return job
    if fmt == "datetime-hash":
        if not sha:
            print("WARNING: No upstream SHA, using datetime", file=sys.stderr)
        elif not re.fullmatch("[a-fA-F0-9]+", sha):
            raise ValueError("Upstream SHA must be hexadecimal")
    suffix = "-" + sha if fmt == "datetime-hash" and sha else ""
    for attempt in range(3):
        if attempt:
            sleep(1)
        name = report_timestamp() + suffix
        if name not in occupied:
            return name
    raise RuntimeError("Could not allocate a free report timestamp")


def path_segment(value: str, option: str) -> str:
    if (not value or value in {".", ".."} or "/" in value or "\\" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError(f"{option} must be one non-empty path segment")
    return value


def report_group_path(value: str, environment: str, branch: str) -> Path:
    parts = value.split("/") if value else [
        path_segment(environment, "--environment"), path_segment(branch, "--branch"),
    ]
    for part in parts:
        path_segment(part, "--group-path")
        if (part in {"history", ".history", "latest", "index.html", ".modified_at", "data", "widgets",
                     ".allure-history-navigation.json"}
                or part.startswith("job_")
                or DATED_REPORT.fullmatch(part)):
            raise ValueError(f"--group-path contains a reserved report name: {part}")
    return Path(*parts)


def public_report_url(base_url: str, group_path: Path, report_name: str) -> str:
    return base_url.rstrip("/") + "/" + "/".join(
        quote(part, safe="") for part in (*group_path.parts, report_name)
    ) + "/"


def check_disjoint(first: Path, second: Path) -> None:
    first, second = first.resolve(), second.resolve()
    if first.is_relative_to(second) or second.is_relative_to(first):
        raise ValueError(f"Report directories overlap: {first} and {second}")
