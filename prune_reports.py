import shutil
import sys
from pathlib import Path


DEFAULT_REPORTS_TO_KEEP = 30


def validate_retention(keep: int) -> None:
    if keep < 0:
        raise ValueError("--reports-to-keep (REPORTS_TO_KEEP) must be non-negative")


def job_id(report_dir):
    try:
        return int(report_dir.name.removeprefix("job_"))
    except ValueError:
        return -1


def retention_key(report: Path) -> tuple:
    from generate_index import parse_modified_at, read_modified_at

    modified = parse_modified_at(read_modified_at(report))
    return (modified.timestamp() if modified else float("-inf"), job_id(report), report.name)


def iter_jobs(folder: Path):
    return (entry for entry in folder.iterdir()
            if entry.name.startswith("job_") and not entry.is_symlink() and entry.is_dir())


def check_retention(folder: Path, incoming: Path, keep: int) -> None:
    if keep == 0:
        return
    key = retention_key(incoming)
    newer = sum(retention_key(report) > key
                for report in iter_jobs(folder) if report.name != incoming.name)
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

    job_reports = sorted(
        iter_jobs(reports_dir),
        key=retention_key,
    )
    reports_to_delete = job_reports[:-keep]

    for report in reports_to_delete:
        shutil.rmtree(report)

    print(
        f"Pruned {len(reports_to_delete)} report(s) from {reports_dir}; "
        f"kept {len(job_reports) - len(reports_to_delete)}"
    )
    return len(reports_to_delete)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python3 prune_reports.py <reports_path> [reports_to_keep]")

    reports_to_keep = int(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_REPORTS_TO_KEEP
    prune_reports(sys.argv[1], reports_to_keep)
