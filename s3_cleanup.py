"""Age-based cleanup for a single owned S3 report namespace."""

from datetime import UTC
from pathlib import Path
from hashlib import sha256
from io import BytesIO
import json
import sys

import generate_index as gui
from s3_tree import read_inline, restore_row, valid_summary
from generate_index import parse_modified_at, report_datetime
from report_paths import path_segment


def select_expired(record, folders, cutoff):
    """Select by individual report time, only when the index fits the live namespace."""
    error = "Unexpected or inconsistent namespace. Run targeted refresh-gui"
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 1:
        raise ValueError(error)
    reports = record.get("reports")
    if not isinstance(reports, dict) or set(reports) != folders - {"history", ".history", "latest"}:
        raise ValueError(error)
    expired = []
    for name, row in reports.items():
        path_segment(name, error)
        if not isinstance(row, dict) or not (
            (name.startswith("job_") and name != "job_") or report_datetime(Path(name))
        ):
            raise ValueError(error)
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


def file_set_digest(files):
    return sha256(json.dumps(sorted(files)).encode()).hexdigest()


def verify_file_set(files, name, marker):
    digest = marker.partition("\nfiles_sha256=")[2].strip()
    if not digest:
        return False
    if digest != file_set_digest(files):
        raise ValueError(f"Changed report file set: {name}. Inspect the snapshot before cleanup")
    return True


def check_navigation(page, legacy=None):
    raw = read_inline(BytesIO(page))
    record = json.loads(raw) if raw is not None else legacy
    if (not isinstance(record, dict) or type(record.get("version")) is not int
            or record["version"] != 1 or not isinstance(record.get("reports"), dict)
            or "latest" not in record or not isinstance(record.get("modified_at", ""), str)
            or (raw is None and record.get("index_sha256") != sha256(page).hexdigest())):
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
    for name in children:
        child = folder / name
        if name in record["reports"]:
            restore_row(child, record["reports"][name])
        else:
            child.mkdir(parents=True, exist_ok=True)
    known = record.get("links", {})
    fallback = "namespace" if record.get("default_namespace") else "project"
    links = {name: known.get(name, fallback) for name in aliases}
    return gui.index_folder(folder, root=root, links=links,
                            default_ns=record.get("default_namespace", "master"))
