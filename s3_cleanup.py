"""Age-based cleanup for a single owned S3 report namespace."""

from datetime import UTC
from pathlib import Path
from hashlib import sha256
from io import BytesIO
import json
import sys

import generate_index as gui
from s3_tree import read_inline, valid_summary
from generate_index import parse_modified_at, report_datetime
from report_paths import path_segment


INDEX_ERROR = "Unexpected or inconsistent namespace. Run targeted refresh-gui"


def check_reports(record, folders=None):
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 1:
        raise ValueError(INDEX_ERROR)
    reports = record.get("reports")
    if not isinstance(reports, dict):
        raise ValueError(INDEX_ERROR)
    if folders is not None and set(reports) != folders - {"history", ".history", "latest"}:
        raise ValueError(INDEX_ERROR)
    return reports


def select_expired(record, folders, cutoff):
    """Use report dates from the index. Only deletion needs a live listing."""
    reports = check_reports(record, folders)
    expired = []
    for name, row in reports.items():
        path_segment(name, INDEX_ERROR)
        if not isinstance(row, dict) or not (
            (name.startswith("job_") and name != "job_") or report_datetime(Path(name))
        ):
            raise ValueError(INDEX_ERROR)
        raw = row.get("modified_at")
        stamp = parse_modified_at(raw) if isinstance(raw, str) else None
        if stamp is None:
            print(f"WARNING: keeping {name} without valid modified_at", file=sys.stderr)
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        if stamp < cutoff:
            expired.append(name)
    return sorted(expired)


HISTORY_FILES = {"history.json", "history-trend.json", "duration-trend.json",
                 "categories-trend.json", "retry-trend.json"}


def check_navigation(page, legacy=None):
    raw = read_inline(BytesIO(page))
    record = json.loads(raw) if raw is not None else legacy
    if raw is None and (not isinstance(record, dict) or record.get("index_sha256") != sha256(page).hexdigest()):
        raise ValueError("Invalid navigation index. Run targeted refresh-gui")
    return validate_navigation(record)


def validate_navigation(record):
    check_reports(record)
    if "latest" not in record or not isinstance(record.get("modified_at", ""), str):
        raise ValueError("Invalid navigation index. Run targeted refresh-gui")
    links = record.get("links", {})
    if not isinstance(links, dict) or any(role not in ("namespace", "project") for role in links.values()):
        raise ValueError("Invalid navigation links. Run targeted refresh-gui")
    if record.get("reports_truncated"):
        raise ValueError("Report index exceeds the metadata size limit. Split the archive before cleanup")
    latest = record["latest"]
    if latest is not None and (not isinstance(latest, dict) or not isinstance(latest.get("path"), str)
                               or latest["path"] not in record["reports"]):
        raise ValueError("Invalid latest link. Run targeted refresh-gui")
    for row in record["reports"].values():
        if not valid_summary(row):
            raise ValueError("Invalid report metadata. Run targeted refresh-gui")
    return record


def render(root, group, record, children, aliases):
    folder = root / group
    reports = {name: record["reports"][name] for name in children if name in record["reports"]}
    for name in children - reports.keys():
        (folder / name).mkdir(parents=True, exist_ok=True)
    known = record.get("links", {})
    fallback = "namespace" if record.get("default_namespace") else "project"
    links = {name: known.get(name, fallback) for name in aliases}
    return gui.index_folder(folder, root=root, links=links, cached_reports=reports,
                            default_ns=record.get("default_namespace", "master"))
