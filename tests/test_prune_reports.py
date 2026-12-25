import pytest

from prune_reports import prune_reports


def create_report(path, job_id):
    report_path = path / f"job_{job_id}"
    report_path.mkdir()
    (report_path / "index.html").write_text(str(job_id))
    (report_path / ".modified_at").write_text("2026-01-02T00:00:00Z")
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
        create_report(tmp_path, job_id)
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


def test_mixed_reports_share_one_limit_and_keep_unknown_dates(tmp_path, capsys):
    import generate_index as gui
    names = ["job_99", "2026-02-01_11-00-00", "2026-02-01_11-00-01-aa", "job_2"]
    for name in names:
        folder = tmp_path / name
        folder.mkdir()
        (folder / "index.html").touch()
        (folder / ".modified_at").write_text(
            "invalid" if name == "job_2" else
            "2025-01-01T00:00:00Z" if name == "job_99" else "2026-01-01T00:00:00Z")
    assert gui.latest_report_for(tmp_path).name == names[2]
    assert prune_reports(tmp_path, keep=1) == 2
    assert {path.name for path in tmp_path.iterdir()} == set(names[2:])
    assert "WARNING" in capsys.readouterr().err


def test_undated_incoming_run_is_kept_above_a_full_window(tmp_path, capsys):
    from prune_reports import check_retention
    first = create_report(tmp_path, 22)
    incoming = create_report(tmp_path, 23)
    (incoming / ".modified_at").write_text("unknown")
    check_retention(tmp_path, incoming, 1)
    assert prune_reports(tmp_path, 1) == 0
    assert incoming.exists() and first.exists()
    assert "WARNING" in capsys.readouterr().err


def test_indexed_date_beats_folder_timestamp_when_pages_marker_is_missing(tmp_path):
    import generate_index as gui
    latest = create_report(tmp_path, 7)
    old = tmp_path / "2026-05-01_00-00-00-dead"
    old.mkdir()
    (old / "index.html").touch()
    (old / ".modified_at").write_text("2025-01-01T00:00:00Z")
    gui.index_folder(tmp_path)
    (old / ".modified_at").unlink()
    assert gui.latest_report_for(tmp_path) == latest
    assert prune_reports(tmp_path, 1) == 1
    assert latest.exists() and not old.exists()


def test_mixed_report_order_is_independent_of_runner_timezone(tmp_path, monkeypatch):
    import time
    import generate_index as gui

    job = create_report(tmp_path, 22)
    (job / ".modified_at").write_text("2026-01-02T10:00:00Z")
    dated = tmp_path / "2026-01-02_11-00-00"
    dated.mkdir()
    (dated / "index.html").touch()
    try:
        with monkeypatch.context() as env:
            env.setenv("TZ", "MSK-3")
            time.tzset()
            assert gui.latest_report_for(tmp_path) == dated
            assert prune_reports(tmp_path, 1) == 1
            assert dated.is_dir()
    finally:
        time.tzset()


@pytest.mark.parametrize("name", ["job_9", "run-blue"])
def test_legacy_timestamp_namespace_is_not_a_snapshot(tmp_path, name):
    import generate_index as gui

    nested = tmp_path / "2025-01-02_00-00-00-abcdef"
    nested.mkdir()
    child = create_report(nested, 9).rename(nested / name)
    (child / "widgets").mkdir()
    (child / "widgets/summary.json").write_text("{}")
    (nested / "index.html").write_text("legacy navigation")
    create_report(tmp_path, 22)
    assert prune_reports(tmp_path, 1) == 0
    assert (child / "index.html").is_file()
    assert nested in gui.iter_index_folders(tmp_path)


def test_partial_dated_snapshot_does_not_get_an_index_or_latest_link(tmp_path):
    import generate_index as gui

    partial = tmp_path / "2027-01-01_00-00-00"
    partial.mkdir()
    (partial / "app.js").touch()
    create_report(tmp_path, 1)
    gui.index_tree(tmp_path)
    assert not (partial / "index.html").exists()
    assert "job_1/" in (tmp_path / "latest/index.html").read_text()
    assert partial.name not in (tmp_path / "index.html").read_text()


def test_incomplete_nested_job_protects_the_legacy_directory(tmp_path):
    parent = tmp_path / "2025-01-02_00-00-00-abcd"
    (parent / "job_3").mkdir(parents=True)
    (parent / "index.html").write_text("legacy navigation")
    (parent / "job_3/app.js").write_text("upload")
    create_report(tmp_path, 22)
    assert prune_reports(tmp_path, 1) == 0
    assert (parent / "job_3/app.js").read_text() == "upload"
