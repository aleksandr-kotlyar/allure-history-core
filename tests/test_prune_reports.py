import pytest

from prune_reports import prune_reports


def create_report(path, job_id):
    report_path = path / f"job_{job_id}"
    report_path.mkdir()
    (report_path / "index.html").write_text(str(job_id))
    return report_path


def test_prune_reports_keeps_latest_jobs_by_numeric_id(tmp_path):
    for job_id in [10, 2, 30, 20]:
        create_report(tmp_path, job_id)
    (tmp_path / "history").mkdir()
    (tmp_path / "index.html").write_text("index")

    removed = prune_reports(tmp_path, keep=2)

    assert removed == 2
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "history",
        "index.html",
        "job_20",
        "job_30",
    ]


def test_prune_reports_ignores_missing_path(tmp_path):
    removed = prune_reports(tmp_path / "missing")

    assert removed == 0


def test_retention_is_deterministic_when_numeric_ids_are_equal_or_absent(tmp_path):
    for report_id in ("zulu", "alpha", "1", "01"):
        create_report(tmp_path, report_id)
    assert prune_reports(tmp_path, keep=1) == 3
    assert [entry.name for entry in tmp_path.iterdir()] == ["job_1"]


def test_prune_reports_keeps_latest_alias(tmp_path):
    for job_id in [10, 15, 20, 25]:
        (tmp_path / f"job_{job_id}").mkdir()
    (tmp_path / "latest").mkdir()
    (tmp_path / "history").mkdir()

    removed = prune_reports(tmp_path, keep=2)

    assert removed == 2
    remaining = {path.name for path in tmp_path.iterdir()}
    assert "latest" in remaining
    assert "history" in remaining
    assert "job_25" in remaining
    assert "job_20" in remaining


def test_zero_limit_preserves_more_than_the_default_number_of_reports(tmp_path):
    reports = [create_report(tmp_path, i) for i in range(31)]
    assert prune_reports(tmp_path, keep=0) == 0
    assert all(report.is_dir() for report in reports)


def test_standalone_prune_rejects_negative_limit_before_deletion(tmp_path):
    report = create_report(tmp_path, 1)
    with pytest.raises(ValueError, match="non-negative"):
        prune_reports(tmp_path, keep=-1)
    assert report.is_dir()
