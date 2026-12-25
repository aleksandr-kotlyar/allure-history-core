import shutil
import sys

from pathlib import Path


DEFAULT_REPORTS_TO_KEEP = 30


def validate_retention(keep: int) -> None:
    if keep < 0:
        raise ValueError("--reports-to-keep (REPORTS_TO_KEEP) must be non-negative")


def dated_reports(folder: Path, *, warn=False):
    from generate_index import is_report_folder, parse_modified_at, read_modified_at, report_name

    for entry in folder.iterdir():
        if entry.is_symlink() or not report_name(entry) or not is_report_folder(entry):
            continue
        if parse_modified_at(read_modified_at(entry)):
            yield entry
        elif warn:
            print(f"WARNING: keeping report without a valid date: {entry}", file=sys.stderr)


def check_retention(folder: Path, incoming: Path, keep: int) -> None:
    if keep == 0:
        return
    from generate_index import entry_sort_key, parse_modified_at, read_modified_at

    if not parse_modified_at(read_modified_at(incoming)):
        return
    key = entry_sort_key(incoming)
    newer = sum(entry_sort_key(report) < key
                for report in dated_reports(folder) if report.name != incoming.name)
    if newer >= keep:
        raise ValueError(f"{incoming.name} falls outside the {keep} most recent reports in {folder}")


def prune_reports(path, keep=DEFAULT_REPORTS_TO_KEEP):
    validate_retention(keep)
    if keep == 0:
        return 0
    reports_dir = Path(path)
    if not reports_dir.exists():
        print(f"Reports path does not exist: {reports_dir}")
        return 0

    from generate_index import entry_sort_key

    job_reports = sorted(dated_reports(reports_dir, warn=True), key=entry_sort_key)
    reports_to_delete = job_reports[keep:]

    for report in reports_to_delete:
        shutil.rmtree(report)

    print(
        f"Pruned {len(reports_to_delete)} report(s) from {reports_dir}; "
        f"kept {len(job_reports) - len(reports_to_delete)}"
    )
    return len(reports_to_delete)
