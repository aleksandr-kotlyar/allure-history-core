from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
import json

import pytest

import generate_index as gui
import s3_adapter as s3
from s3_cleanup import file_set_digest
from tests.test_s3_adapter import MemoryS3
from tests.test_s3_publish import embedded, publication


CUTOFF = datetime(2026, 1, 1, tzinfo=UTC)
GROUP = "dev/app/master"
ROOT = "archive/" + GROUP + "/"
OLD = "2025-01-01T00:00:00Z"


def record(**dates):
    return {"version": 1, "reports": {name: {"modified_at": date} for name, date in dates.items()}}


def test_select_expired_returns_only_old_valid_entries():
    from s3_cleanup import select_expired
    rows = record(job_alpha=OLD, job_2="2026-01-01T03:00:00+03:00", job_3="2026-06-01T00:00:00Z",
                  **{"2026-02-01_11-00-01-aa": "2025-12-31T23:59:59"})
    folders = set(rows["reports"]) | {"history", ".history", "latest"}
    assert select_expired(rows, folders, CUTOFF) == ["2026-02-01_11-00-01-aa", "job_alpha"]


@pytest.mark.parametrize("data,folders", [
    (record(job_1=OLD), {"job_1", "extra"}),
    (record(job_1=OLD), set()),
    (record(**{"job_1/../other": OLD}), {"job_1/../other"}),
    ({"version": True, "reports": {}}, set()),
    ({"version": 1, "reports": {"job_1": []}}, {"job_1"}),
])
def test_select_expired_mismatch_raises(data, folders):
    from s3_cleanup import select_expired
    with pytest.raises(ValueError, match="refresh-gui"):
        select_expired(data, folders, CUTOFF)


def test_select_expired_warns_on_bad_timestamp(capsys):
    from s3_cleanup import select_expired
    assert select_expired(record(job_2="broken", job_1=OLD), {"job_1", "job_2", "latest"}, CUTOFF) == ["job_1"]
    warning = capsys.readouterr().err
    assert "WARNING" in warning and "job_2" in warning


def seed(tmp_path, dates=(OLD,), sibling=False):
    client = MemoryS3()
    root = tmp_path / "store"
    for group in [GROUP] + (["dev/app/next"] if sibling else []):
        base = root / group
        for i, date in enumerate(dates, 1):
            report = base / f"job_{i}"
            (report / "widgets").mkdir(parents=True)
            (report / "widgets/summary.json").write_text('{"statistic":{"total":1}}')
            (report / "index.html").write_text("<html>Allure report</html>")
            digest = file_set_digest({"index.html", "widgets/summary.json", ".modified_at"})
            (report / ".modified_at").write_text(f"{date}\n\nfiles_sha256={digest}\n")
        (base / "history").mkdir()
        (base / "history/history.json").write_text("{}")
        (base / ".modified_at").write_text(OLD)
    gui.index_tree(root)
    for path in root.rglob("*"):
        if path.is_file():
            client.add("archive/" + path.relative_to(root).as_posix(), path.read_bytes(), **s3.HTML_HEADERS)
    return client


def clean(client, *, apply=True, path=GROUP):
    args = s3.parser().parse_args(["cleanup", "--s3-uri", "s3://reports/archive", "--path", path,
                                  "--before", CUTOFF.isoformat()] + (["--apply"] if apply else []))
    s3.cleanup(args, client)


def test_preview_never_writes_or_locks(tmp_path, capsys):
    client = seed(tmp_path)
    before = deepcopy(client.objects)
    clean(client, apply=False)
    assert GROUP + "/job_1" in capsys.readouterr().out
    assert client.objects == before and not client.writes


def test_preview_lists_candidates_from_namespace_index_without_report_requests(tmp_path, capsys, monkeypatch):
    client = seed(tmp_path, [OLD] * 100 + ["2026-03-01T00:00:00Z"])
    monkeypatch.setattr(client, "head_object", lambda **_: pytest.fail("Unexpected HEAD in preview"))
    capsys.readouterr()
    clean(client, apply=False)
    output = capsys.readouterr()
    assert client.listings == [(ROOT, "/")]
    assert client.reads == [ROOT + "index.html"]
    assert not client.writes
    assert output.out.splitlines() == sorted(f"Candidate: {GROUP}/job_{i}" for i in range(1, 101))


def test_partial_cleanup_only_changes_local_index_and_expired_files(tmp_path, capsys):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z", ""))
    before = deepcopy(client.objects)
    clean(client)
    assert "WARNING" in capsys.readouterr().err
    page = ROOT + "index.html"
    assert set(embedded(client.objects[page]["body"])["reports"]) == {"job_2", "job_3"}
    assert all(not key.startswith(ROOT + "job_1/") for key in client.objects)
    assert all(client.objects[key] == value for key, value in before.items()
               if key != page and not key.startswith(ROOT + "job_1/"))
    assert all(key.startswith(ROOT) for key in client.reads)
    assert all(key.startswith(ROOT) for key, _ in client.listings)


@pytest.mark.parametrize("extra", ["foreign.bin", "latest/unknown", "job_1/custom.txt", "history/unknown",
                                    ".history/data", "job_1/.partial", "job_1/widgets/.partial",
                                    "job_1/data/attachments/deadbeef.log.part",
                                    "job_1/data/attachments/20260101.csv.partial",
                                    "job_1/data/private.csv", "job_1/data/attachments/personal.txt",
                                    "job_1/history/unknown.json", "job_2/index.html", "job_1/"])
def test_foreign_or_unfinished_upload_prevents_removal(tmp_path, extra):
    client = seed(tmp_path)
    client.add(ROOT + extra, b"preserve")
    before = deepcopy(client.objects)
    with pytest.raises((ValueError, RuntimeError)):
        clean(client)
    assert client.objects == before


@pytest.mark.parametrize("key", ["index.html", "job_1/index.html", "job_1/widgets/summary.json"])
def test_missing_objects_stop_deletion(tmp_path, key):
    client = seed(tmp_path)
    del client.objects[ROOT + key]
    before = deepcopy(client.objects)
    with pytest.raises((ValueError, RuntimeError)):
        clean(client)
    assert client.objects == before


def test_mixed_namespace_warns_and_skips(tmp_path, capsys):
    client = seed(tmp_path)
    client.add(ROOT + "nested/job_2/index.html", b"report")
    before = deepcopy(client.objects)
    clean(client)
    assert "WARNING" in capsys.readouterr().err
    assert client.objects == before


def test_cascade_stops_at_sibling_without_dangling_redirect(tmp_path):
    client = seed(tmp_path, sibling=True)
    before = deepcopy(client.objects)
    clean(client)
    assert not any(key.startswith(ROOT) for key in client.objects)
    project = "archive/dev/app/"
    assert b"master/" not in client.objects[project + "index.html"]["body"]
    page = client.objects[project + "index.html"]["body"]
    assert b"next/latest/" in page
    assert embedded(page)["links"] == {"next": "namespace"}
    assert b"app/latest/" in client.objects["archive/dev/index.html"]["body"]
    alias = client.objects[project + "latest/index.html"]["body"]
    assert b"No reports yet" in alias and b"refresh" not in alias
    assert all(client.objects[k] == v for k, v in before.items() if not k.startswith(project))


@pytest.mark.parametrize("extra", [".unknown", "partial/x", "latest/user.txt", ".allure-history-index.lock", ""])
def test_cascade_observes_even_hidden_or_incomplete_siblings(tmp_path, extra):
    client = seed(tmp_path)
    base = "archive/dev/app/"
    client.add(base + extra, b"keep")
    clean(client)
    assert client.objects[base + extra]["body"] == b"keep"
    assert base + "index.html" in client.objects
    assert b'href="partial/' not in client.objects[base + "index.html"]["body"]
    assert "archive/dev/index.html" in client.objects
    assert not any(key.startswith(ROOT) for key in client.objects)


@pytest.mark.parametrize("legacy_marker", [False, True])
def test_remove_last_then_recreate_namespace(tmp_path, monkeypatch, publication, legacy_marker):
    args, client, *_ = publication
    client.objects = seed(tmp_path).objects
    if not legacy_marker:
        del client.objects[ROOT + ".modified_at"]
    clean(client)
    assert set(client.objects) == {"archive/index.html"}
    assert b"No reports yet" in client.objects["archive/index.html"]["body"]
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", GROUP)
    s3.publish_job(args, client)
    assert ROOT + "job_3/index.html" in client.objects
    assert b"master/" in client.objects["archive/dev/app/index.html"]["body"]
    assert b"dev/" in client.objects["archive/index.html"]["body"]


def test_concurrent_replacement_or_late_file_survives(tmp_path, monkeypatch):
    client = seed(tmp_path)
    original = client.paginate
    def paginate(**kwargs):
        yield from original(**kwargs)
        if kwargs["Prefix"] == ROOT + "job_1/":
            client.add(ROOT + "job_1/index.html", b"new")
            client.add(ROOT + "job_1/late", b"late")
    monkeypatch.setattr(client, "paginate", paginate)
    with pytest.raises(RuntimeError):
        clean(client)
    assert client.objects[ROOT + "job_1/index.html"]["body"] == b"new"
    assert ROOT + "job_1/late" in client.objects
    assert ROOT + "index.html" in client.objects


def test_cleanup_stops_on_list_error(tmp_path, monkeypatch):
    client = seed(tmp_path)
    before = deepcopy(client.objects)
    original = client.paginate
    def paginate(**kwargs):
        for page in original(**kwargs):
            yield page
            if kwargs["Prefix"] == ROOT + "job_1/":
                raise RuntimeError("interrupted listing")
    monkeypatch.setattr(client, "paginate", paginate)
    with pytest.raises(RuntimeError, match="interrupted"):
        clean(client)
    assert client.objects == before


@pytest.mark.parametrize("path", ["", "/", "../app", "dev/*", "dev/job_1", "dev/latest"])
def test_exact_namespace_required(tmp_path, path):
    client = MemoryS3()
    with pytest.raises(ValueError):
        clean(client, path=path)
    assert not client.writes and not client.listings


def test_cleanup_respects_active_publisher(tmp_path, monkeypatch):
    client = seed(tmp_path)
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "0")
    with s3.publish_lock(client, "reports", "archive/", group=Path(GROUP)):
        before = deepcopy(client.objects)
        with pytest.raises(TimeoutError):
            clean(client)
        assert before == client.objects and not client.listings


def test_cleanup_refuses_corrupt_navigation_or_foreign_history(tmp_path):
    client = seed(tmp_path)
    for name in ("history/history.json", "latest/index.html", "index.html"):
        key = ROOT + name
        original = client.objects[key]
        client.add(key, b"private document")
        before = deepcopy(client.objects)
        with pytest.raises(ValueError):
            clean(client)
        assert client.objects == before
        client.objects[key] = original


def test_cleanup_does_not_remove_parent_with_foreign_index(tmp_path):
    client = seed(tmp_path)
    client.add("archive/dev/app/index.html", b"private data")
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="refresh-gui"):
        clean(client)
    assert before == client.objects
    assert client.objects["archive/dev/app/index.html"]["body"] == b"private data"
    assert "archive/dev/index.html" in client.objects


def test_legacy_cleanup_migrates_verified_sidecar(tmp_path):
    from hashlib import sha256
    client = seed(tmp_path, (OLD, "2026-04-04T00:00:00Z"))
    key = ROOT + "index.html"
    sidecar = ROOT + gui.NAVIGATION_METADATA_FILENAME
    record = embedded(client.objects[key]["body"])
    # The old standalone format included directory and latest timestamps.
    record["modified_at"] = OLD
    record["latest"]["modified_at"] = record["reports"]["job_2"]["modified_at"]
    page = b"legacy HTML"
    record["index_sha256"] = sha256(page).hexdigest()
    client.add(key, page)
    client.add(sidecar, json.dumps(record).encode(), **s3.navigation_headers(sidecar))
    clean(client)
    assert sidecar not in client.objects
    assert set(embedded(client.objects[key]["body"])["reports"]) == {"job_2"}


@pytest.mark.parametrize("legacy", [False, True])
def test_cleanup_accepts_report_dates_with_or_without_duplicate_index_dates(tmp_path, legacy):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    key = ROOT + "index.html"
    record = embedded(client.objects[key]["body"])
    if legacy:
        record["modified_at"] = OLD
        record["latest"]["modified_at"] = record["reports"]["job_2"]["modified_at"]
    else:
        record.pop("modified_at", None)
        record["latest"].pop("modified_at", None)
    client.add(key, (gui.NAVIGATION_TAG + gui.encode_navigation(record) + "</script>").encode())

    clean(client)

    assert ROOT + "job_1/index.html" not in client.objects
    assert ROOT + "job_2/index.html" in client.objects
    assert embedded(client.objects[key]["body"])["reports"] == {"job_2": record["reports"]["job_2"]}


def test_partial_cleanup_refuses_incomplete_retained_report(tmp_path):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    del client.objects[ROOT + "job_2/index.html"]
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="Incomplete retained"):
        clean(client)
    assert before == client.objects


def test_partial_cleanup_repairs_stale_redirect_before_removing_target(tmp_path):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    key = ROOT + "latest/index.html"
    client.add(key, gui.REDIRECT_HTML_TEMPLATE.format(href="../job_1/").encode())
    clean(client)
    assert b"job_2/" in client.objects[key]["body"]
    assert client.writes.index(("put", key)) < client.writes.index(("delete", ROOT + "job_1/index.html"))


def test_late_parent_validation_failure_does_not_remove_namespace(tmp_path):
    client = seed(tmp_path)
    key = "archive/dev/" + gui.NAVIGATION_METADATA_FILENAME
    client.add("archive/dev/index.html", b"old unverified index")
    client.add(key, b'{"version":1,"modified_at":"","latest":null}', **s3.navigation_headers(key))
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="refresh-gui"):
        clean(client)
    assert before == client.objects


def test_new_sibling_can_register_after_concurrent_last_report_cleanup(tmp_path, publication, monkeypatch):
    import github_adapter
    args, client, *_ = publication
    client.objects = seed(tmp_path).objects
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "dev/app/next")
    build = github_adapter.build_report

    def build_while_previous_group_expires(**kwargs):
        build(**kwargs)
        clean(client)
        assert not any(key.startswith("archive/dev/") for key in client.objects)

    monkeypatch.setattr(github_adapter, "build_report", build_while_previous_group_expires)
    s3.publish_job(args, client)
    assert "archive/dev/app/next/job_3/index.html" in client.objects
    assert b"next/latest/" in client.objects["archive/dev/app/index.html"]["body"]
    assert b"dev/" in client.objects["archive/index.html"]["body"]


def test_partial_cleanup_preserves_absolute_latest_after_refresh(tmp_path):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    key = ROOT + "latest/index.html"
    href = f"https://reports.test/{GROUP}/job_2/"
    body = gui.REDIRECT_HTML_TEMPLATE.format(href=href).encode()
    client.add(key, body)
    clean(client)
    assert ("put", key) not in client.writes
    assert client.objects[key]["body"] == body


@pytest.mark.parametrize("stamp", ["2026-03-01T00:00:00Z", OLD + "\nreport_id=changed", ""])
def test_cleanup_rejects_replaced_report_even_with_stable_listing(tmp_path, stamp):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    key = ROOT + "job_1/.modified_at"
    checksum = client.objects[key]["body"].splitlines()[-1]
    client.add(key, stamp.encode() + b"\n" + checksum)
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="refresh-gui"):
        clean(client)
    assert client.objects == before
    assert ROOT + "job_2/.modified_at" not in client.reads


def test_first_failed_delete_keeps_the_old_index_retryable(tmp_path, monkeypatch):
    client = seed(tmp_path, (OLD, OLD, "2026-03-01T00:00:00Z"))
    original = client.delete_object
    before = deepcopy(client.objects)
    removed = []

    def delete(**kwargs):
        if kwargs["Key"].startswith(ROOT + "job_"):
            removed.append(kwargs["Key"])
            if len(removed) == 1:
                raise RuntimeError("delete failed")
        return original(**kwargs)

    monkeypatch.setattr(client, "delete_object", delete)
    with pytest.raises(RuntimeError, match="delete failed"):
        clean(client)
    assert client.objects == before
    clean(client)
    for job in ("job_1", "job_2"):
        assert [k for k in removed if k.startswith(ROOT + job + "/")][-1] == ROOT + job + "/index.html"
    assert ROOT + "job_3/index.html" in client.objects


def test_bad_date_type_keeps_the_report_and_its_summary(tmp_path, capsys):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    key = ROOT + "index.html"
    body = client.objects[key]["body"]
    body = body.replace(b'"job_2":{"modified_at":"2026-03-01T00:00:00Z"', b'"job_2":{"modified_at":123')
    client.add(key, body)
    clean(client)
    assert "WARNING" in capsys.readouterr().err
    assert embedded(client.objects[key]["body"])["reports"]["job_2"]["statistic"]["total"] == 1
    assert ROOT + "job_2/index.html" in client.objects
    assert ROOT + "job_1/index.html" not in client.objects


def test_oversized_namespace_stops_cleanup_without_a_refresh_loop(tmp_path, monkeypatch):
    monkeypatch.setattr(gui, "MAX_NAVIGATION_BYTES", 500)
    client = seed(tmp_path, [OLD] * 10)
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="size limit"):
        clean(client)
    assert client.objects == before


def test_corrupt_default_stops_before_deleting_the_last_report(tmp_path):
    client = seed(tmp_path, sibling=True)
    key = "archive/dev/app/index.html"
    page = client.objects[key]["body"].replace(b'"default_namespace":"master"', b'"default_namespace":"a/b"')
    client.add(key, page)
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="default namespace"):
        clean(client)
    assert client.objects == before
    assert not any(key.startswith(ROOT) for _, key in client.writes)


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("summary", [b'{"time":{"start":1}}', b'{"time":{"start":2000000000000}}', b'{"time":null}'])
def test_markerless_snapshot_is_skipped_without_reading_summary(tmp_path, capsys, apply, summary):
    client = seed(tmp_path)
    del client.objects[ROOT + "job_1/.modified_at"]
    client.add(ROOT + "job_1/widgets/summary.json", summary)
    before = deepcopy(client.objects)
    clean(client, apply=apply)
    result = capsys.readouterr()
    if apply:
        assert "WARNING" in result.err and GROUP + "/job_1" in result.err
    else:
        assert not result.err and f"Candidate: {GROUP}/job_1" in result.out
    assert "Expired:" not in result.out
    assert ROOT + "job_1/widgets/summary.json" not in client.reads
    assert before == client.objects
    assert not any(key.startswith(ROOT) for _, key in client.writes)


def test_skipped_snapshot_keeps_namespace_history_and_latest(tmp_path, capsys):
    client = seed(tmp_path, (OLD, "2025-03-01T00:00:00Z"))
    del client.objects[ROOT + "job_2/.modified_at"]
    before = deepcopy(client.objects)
    clean(client)
    result = capsys.readouterr()
    assert GROUP + "/job_2" in result.err and GROUP + "/job_2" not in result.out
    assert not any(k.startswith(ROOT + "job_1/") for k in client.objects)
    assert set(embedded(client.objects[ROOT + "index.html"]["body"])["reports"]) == {"job_2"}
    assert all(client.objects[key] == value for key, value in before.items()
               if key != ROOT + "index.html" and not key.startswith(ROOT + "job_1/"))


def test_last_delete_failure_requires_a_complete_snapshot_before_retry(tmp_path, monkeypatch):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    backup = deepcopy(client.objects)
    original = client.delete_object

    def delete(**kwargs):
        if kwargs["Key"] == ROOT + "job_1/index.html":
            raise RuntimeError("interrupted")
        return original(**kwargs)

    monkeypatch.setattr(client, "delete_object", delete)
    with pytest.raises(RuntimeError, match="interrupted"):
        clean(client)
    monkeypatch.setattr(client, "delete_object", original)
    with pytest.raises(ValueError, match="Restore the snapshot"):
        clean(client)
    for key, value in backup.items():
        if key.startswith(ROOT + "job_1/"):
            client.objects[key] = value
        else:
            assert client.objects[key] == value
    clean(client)
    assert ROOT + "job_1/index.html" not in client.objects
    assert ROOT + "job_2/index.html" in client.objects


def test_generated_custom_assets_expire_but_extra_files_block_cleanup(publication, monkeypatch):
    args, client, _, _ = publication
    args.provider = "gitlab"
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", GROUP)
    for job, stamp in (("3", OLD), ("4", "2026-03-01T00:00:00Z")):
        args.public_dir = "public-" + job
        monkeypatch.setenv("CI_JOB_ID", job)
        monkeypatch.setenv("CI_PIPELINE_CREATED_AT", stamp)
        s3.publish_job(args, client)
    # The generator fixture writes a nonstandard attachment.
    assert ROOT + "job_3/data/log.txt" in client.objects
    extra = ROOT + "job_3/data/attachments/deadbeef.log"
    client.add(extra, b"private upload")
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="Changed report file set"):
        clean(client)
    assert before == client.objects
    del client.objects[extra]
    clean(client)
    assert not any(key.startswith(ROOT + "job_3/") for key in client.objects)
    assert ROOT + "job_4/data/log.txt" in client.objects


def test_malformed_parent_links_stop_before_any_removal(tmp_path):
    client = seed(tmp_path, sibling=True)
    key = "archive/dev/app/index.html"
    client.add(key, client.objects[key]["body"].replace(b'"links":', b'"links":null,"ignored":'))
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="Invalid"):
        clean(client)
    assert before == client.objects


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("marker", [OLD, OLD + "\nfiles_sha256="])
def test_unverified_attachments_survive_with_warning(tmp_path, capsys, apply, marker):
    client = seed(tmp_path)
    client.add(ROOT + "job_1/.modified_at", marker.encode())
    client.add(ROOT + "job_1/data/attachments/deadbeef.log", b"private upload")
    before = deepcopy(client.objects)
    clean(client, apply=apply)
    result = capsys.readouterr()
    if apply:
        assert "WARNING" in result.err and GROUP + "/job_1" in result.err and "files_sha256" in result.err
    else:
        assert not result.err and f"Candidate: {GROUP}/job_1" in result.out
    assert "Expired:" not in result.out
    assert client.objects == before
    assert not any(key.startswith(ROOT) for _, key in client.writes)
    assert not any("attachments" in key for key in client.reads)


def test_apply_rechecks_preview_candidates_and_keeps_legacy_plugins(tmp_path, capsys):
    client = seed(tmp_path, (OLD, OLD))
    client.add(ROOT + "job_1/.modified_at", OLD.encode())
    client.add(ROOT + "job_1/plugins/custom/file.js", b"plugin")
    before = deepcopy(client.objects)
    capsys.readouterr()
    clean(client, apply=False)
    assert capsys.readouterr().out.splitlines() == [f"Candidate: {GROUP}/job_1", f"Candidate: {GROUP}/job_2"]
    assert before == client.objects and not client.writes

    clean(client)
    output = capsys.readouterr()
    assert GROUP + "/job_1" in output.err
    assert [line for line in output.out.splitlines() if line.startswith("Expired:")] == [f"Expired: {GROUP}/job_2"]
    assert not any(k.startswith(ROOT + "job_2/") for k in client.objects)
    assert all(client.objects[k] == v for k, v in before.items() if k.startswith((ROOT + "job_1/", ROOT + "history/")))
    assert b"../job_1/" in client.objects[ROOT + "latest/index.html"]["body"]
    assert set(embedded(client.objects[ROOT + "index.html"]["body"])["reports"]) == {"job_1"}


def test_file_set_mismatch_aborts_before_removing_verified_neighbours(tmp_path):
    client = seed(tmp_path, (OLD, OLD))
    client.add(ROOT + "job_2/data/attachments/deadbeef.log", b"private upload")
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="Changed report file set"):
        clean(client)
    assert client.objects == before


def test_interrupted_removal_cannot_turn_a_damaged_snapshot_into_a_legacy_report(tmp_path, monkeypatch):
    client = seed(tmp_path, (OLD, OLD))
    prefix = ROOT + "job_1/"
    client.add(prefix + "app.js", b"asset")
    digest = file_set_digest({"index.html", "widgets/summary.json", ".modified_at", "app.js"})
    client.add(prefix + ".modified_at", f"{OLD}\n\nfiles_sha256={digest}\n".encode())
    original = client.delete_object

    def interrupt(**kwargs):
        if kwargs["Key"] == prefix + "widgets/summary.json":
            raise RuntimeError("interrupted")
        return original(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(client, "delete_object", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            clean(client)
    assert prefix + "app.js" not in client.objects
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="Changed report file set"):
        clean(client)
    assert before == client.objects
    assert prefix + ".modified_at" in client.objects
    assert ROOT + "job_2/index.html" in client.objects
