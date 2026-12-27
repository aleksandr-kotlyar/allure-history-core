from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
import json
from unittest.mock import Mock

from botocore.exceptions import ClientError
import pytest

import generate_index as gui
import s3_adapter as s3
from tests.test_s3_adapter import MemoryS3
from tests.test_s3_publish import embedded, publication


CUTOFF = datetime(2026, 1, 1, tzinfo=UTC)
GROUP = "dev/app/master"
ROOT = "archive/" + GROUP + "/"
PARENT = "archive/dev/app/"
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
    with pytest.raises(ValueError, match="inconsistent namespace"):
        select_expired(data, folders, CUTOFF)


def test_select_expired_warns_on_bad_timestamp(capsys):
    from s3_cleanup import select_expired
    assert select_expired(record(job_2="broken", job_1=OLD), {"job_1", "job_2", "latest"}, CUTOFF) == ["job_1"]
    warning = capsys.readouterr().err
    assert "WARNING" in warning and "job_2" in warning


def seed(tmp_path, dates=(OLD,), sibling=False, group_path=GROUP):
    client = MemoryS3()
    root = tmp_path / "store"
    for group in [group_path] + (["dev/app/next"] if sibling else []):
        base = root / group
        for i, date in enumerate(dates, 1):
            report = base / f"job_{i}"
            (report / "widgets").mkdir(parents=True)
            (report / "widgets/summary.json").write_text('{"statistic":{"total":1}}')
            (report / "index.html").write_text("<html>Allure report</html>")
            (report / ".modified_at").write_text(f"{date}\n")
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


def test_preview_never_writes(tmp_path, capsys):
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
    assert not client.listings
    assert client.reads == [ROOT + "index.html"]
    assert not client.writes
    assert output.out.splitlines() == sorted(f"Candidate: {GROUP}/job_{i}" for i in range(1, 101))


def test_cleanup_without_expired_rows_only_reads_the_index(tmp_path, monkeypatch):
    client = seed(tmp_path, ("2026-03-01T00:00:00Z",))
    # Legacy namespace markers can be stale even while reports are active.
    assert client.objects[ROOT + ".modified_at"]["body"] == OLD.encode()
    monkeypatch.setattr(client, "head_object", lambda **_: pytest.fail("Unexpected HEAD"))
    clean(client)
    assert client.reads == [ROOT + "index.html"]
    assert not client.listings and not client.writes


def test_cleanup_rechecks_index_changed_between_get_and_listing(tmp_path, monkeypatch):
    client = seed(tmp_path)
    page = ROOT + "index.html"
    get = client.get_object

    def change_index(**kwargs):
        response = get(**kwargs)
        if client.reads == [page]:
            for key in (page, ROOT + "job_1/.modified_at"):
                client.add(key, client.objects[key]["body"].replace(OLD.encode(), b"2026-03-01T00:00:00Z"))
        return response

    monkeypatch.setattr(client, "get_object", change_index)
    clean(client)
    assert client.reads == [page, page]
    assert not any(key.startswith(ROOT) for _, key in client.writes)
    assert ROOT + "job_1/index.html" in client.objects


def test_cleanup_renders_retained_reports_directly_from_the_index(tmp_path):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z", "2026-02-01T00:00:00Z"))
    page = ROOT + "index.html"
    record = embedded(client.objects[page]["body"])
    retained = {"job_2", "job_3"}
    result = s3.retention.render(tmp_path / "output", Path(GROUP), record, retained, set())
    assert {p.name for p in result.parent.iterdir()} == {"latest", "index.html"}
    assert embedded(result.read_bytes())["reports"] == {k: record["reports"][k] for k in retained}
    assert (result.parent / "latest/index.html").read_bytes() == client.objects[ROOT + "latest/index.html"]["body"]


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
    assert client.reads.count(page) == 1
    assert all(key.startswith(ROOT) for key in client.reads)
    assert all(key.startswith(ROOT) for key, _ in client.listings)


@pytest.mark.parametrize("extra", ["foreign.bin", "latest/unknown", "history/unknown",
                                    ".history/data", "job_2/index.html"])
def test_objects_outside_indexed_reports_prevent_namespace_removal(tmp_path, extra):
    client = seed(tmp_path)
    client.add(ROOT + extra, b"preserve")
    before = deepcopy(client.objects)
    with pytest.raises((ValueError, RuntimeError)):
        clean(client)
    assert client.objects == before


def test_missing_namespace_index_stops_deletion(tmp_path):
    client = seed(tmp_path)
    del client.objects[ROOT + "index.html"]
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="Missing index"):
        clean(client)
    assert client.objects == before


@pytest.mark.parametrize("extra", ["custom.txt", ".partial", "widgets/.partial", "data/log.part",
                                   "data/attachments/personal.txt", "history/unknown.json", ""])
def test_cleanup_owns_every_key_inside_the_exact_expired_prefix(tmp_path, extra):
    client = seed(tmp_path, (OLD,) + ("2026-03-01T00:00:00Z",) * 9)
    client.add(ROOT + "job_1/" + extra, b"owned")
    keep = ROOT + "job_10/" + extra
    client.add(keep, b"keep")
    clean(client)
    assert not any(key.startswith(ROOT + "job_1/") for key in client.objects)
    assert client.objects[keep]["body"] == b"keep"
    assert ROOT + "history/history.json" in client.objects


def test_mixed_namespace_warns_and_skips(tmp_path, capsys):
    client = seed(tmp_path)
    client.add(ROOT + "nested/job_2/index.html", b"report")
    before = deepcopy(client.objects)
    clean(client)
    assert "WARNING" in capsys.readouterr().err
    assert client.objects == before


def test_last_report_cleanup_keeps_sibling_without_dangling_redirect(tmp_path):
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


@pytest.mark.parametrize("extra", [".unknown", "partial/x", "latest/user.txt", ".other.lock", ""])
def test_parent_keeps_hidden_or_incomplete_siblings(tmp_path, extra):
    client = seed(tmp_path)
    base = "archive/dev/app/"
    client.add(base + extra, b"keep")
    clean(client)
    assert client.objects[base + extra]["body"] == b"keep"
    assert base + "index.html" in client.objects
    assert b'href="partial/' not in client.objects[base + "index.html"]["body"]
    assert "archive/dev/index.html" in client.objects
    assert not any(key.startswith(ROOT) for key in client.objects)


def test_cleanup_of_top_level_namespace_preserves_archive_root(tmp_path):
    client = seed(tmp_path, group_path="master")
    clean(client, path="master")
    assert set(client.objects) == {"archive/index.html", "archive/latest/index.html"}
    assert b"master/" not in client.objects["archive/index.html"]["body"]
    assert client.objects["archive/latest/index.html"]["body"] == gui.EMPTY_LATEST


@pytest.mark.parametrize("legacy_marker", [False, True])
def test_remove_last_then_recreate_namespace(tmp_path, monkeypatch, publication, legacy_marker):
    args, client, *_ = publication
    client.objects = seed(tmp_path).objects
    if not legacy_marker:
        del client.objects[ROOT + ".modified_at"]
    before = deepcopy(client.objects)
    clean(client)
    assert set(client.objects) == {k for k in before if not k.startswith(ROOT)}
    assert b"No reports yet" in client.objects[PARENT + "index.html"]["body"]
    assert client.objects[PARENT + "latest/index.html"]["body"] == gui.EMPTY_LATEST
    assert all(client.objects[k] == v for k, v in before.items() if not k.startswith(PARENT))
    assert all(k.startswith(PARENT) for k in client.reads)
    assert all(k.startswith(PARENT) for k, _ in client.listings)
    removed = client.writes.index(("delete", ROOT + "index.html"))
    assert client.writes.index(("delete", ROOT + "job_1/index.html")) < removed
    assert removed < client.writes.index(("put", PARENT + "latest/index.html"))
    assert removed < client.writes.index(("put", PARENT + "index.html"))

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
    with pytest.raises(ClientError, match="PreconditionFailed"):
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


@pytest.mark.parametrize("path", [
    "", "/", "  ", "../app", "/dev", "dev/*", "dev/job_1", "dev/latest", "dev/../bad",
    "dev//a", "dev/evil\\x", "dev/2026-10-26_09-00-00", s3.LEGACY_LOCK_DIR, s3.LEGACY_LOCK_DIR + "/groups",
])
def test_exact_namespace_required(tmp_path, path):
    client = MemoryS3()
    with pytest.raises(ValueError):
        clean(client, path=path)
    assert not client.writes and not client.listings and not client.reads


def test_cleanup_ignores_legacy_locks(tmp_path, monkeypatch):
    client = seed(tmp_path)
    prefix = "archive/.allure-history-locks/"
    client.add(prefix + "groups/" + GROUP, b"stale")
    client.add(prefix + "parents", b"stale")
    head = Mock(wraps=client.head_object)
    monkeypatch.setattr(client, "head_object", head)

    clean(client)
    assert not any(key.startswith(ROOT) for key in client.objects)
    keys = client.reads + [call.kwargs["Key"] for call in head.call_args_list]
    keys += [key for _, key in client.writes] + [path for path, _ in client.listings]
    assert not any(key.startswith(prefix) for key in keys)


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
    with pytest.raises(ValueError, match="Invalid navigation index"):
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


def test_cleanup_skips_all_report_reads_and_lists_only_expired_prefixes_once(tmp_path, monkeypatch):
    client = seed(tmp_path, (OLD, OLD) + ("2026-03-01T00:00:00Z",) * 100)
    head = client.head_object

    def track(**kwargs):
        assert not kwargs["Key"].startswith(ROOT + "job_")
        return head(**kwargs)

    monkeypatch.setattr(client, "head_object", track)
    clean(client)
    assert not any(key.startswith(ROOT + "job_") for key in client.reads)
    reports = [key for key, _ in client.listings if key.startswith(ROOT + "job_")]
    assert reports == [ROOT + "job_1/", ROOT + "job_2/"]
    assert client.listings.count((ROOT, "/")) == 1
    assert len(embedded(client.objects[ROOT + "index.html"]["body"])["reports"]) == 100


def test_missing_retained_prefix_still_stops_cleanup(tmp_path):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    client.objects = {k: v for k, v in client.objects.items() if not k.startswith(ROOT + "job_2/")}
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="inconsistent namespace"):
        clean(client)
    assert client.objects == before


def test_cleanup_deletes_reports_before_updating_redirect_and_index(tmp_path):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    key = ROOT + "latest/index.html"
    client.add(key, gui.REDIRECT_HTML_TEMPLATE.format(href="../job_1/").encode())
    clean(client)
    assert b"job_2/" in client.objects[key]["body"]
    last_delete = client.writes.index(("delete", ROOT + "job_1/index.html"))
    assert last_delete < client.writes.index(("put", key)) < client.writes.index(("put", ROOT + "index.html"))


def test_cleanup_ignores_unmanaged_navigation_above_the_parent(tmp_path):
    client = seed(tmp_path)
    key = "archive/dev/" + gui.NAVIGATION_METADATA_FILENAME
    client.add("archive/dev/index.html", b"old unverified index")
    client.add(key, b'{"version":1,"modified_at":"","latest":null}', **s3.navigation_headers(key))
    before = deepcopy(client.objects)
    clean(client)
    assert all(client.objects[k] == v for k, v in before.items() if not k.startswith(PARENT))
    assert not any(key.startswith(ROOT) for key in client.objects)


@pytest.mark.parametrize("failed", ["index.html", "latest/index.html"])
def test_failed_namespace_delete_keeps_next_publication_reachable(tmp_path, publication, monkeypatch, failed):
    args, client, *_ = publication
    client.objects = seed(tmp_path).objects
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", GROUP)
    before = deepcopy(client.objects)
    delete = client.delete_object

    def interrupt(**kwargs):
        if kwargs["Key"] == ROOT + failed:
            raise RuntimeError("interrupted")
        return delete(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(client, "delete_object", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            clean(client)
    assert ROOT + "job_1/index.html" not in client.objects
    assert all(client.objects[k] == v for k, v in before.items() if not k.startswith(ROOT))

    s3.publish_job(args, client)
    for path, child in [("", "dev"), ("dev/", "app"), ("dev/app/", "master"), (GROUP + "/", "job_3")]:
        assert f'href="{child}/"'.encode() in client.objects["archive/" + path + "index.html"]["body"]
    assert ROOT + "job_3/index.html" in client.objects
    assert b"../job_3/" in client.objects[ROOT + "latest/index.html"]["body"]


def test_new_sibling_can_register_after_concurrent_last_report_cleanup(tmp_path, publication, monkeypatch):
    import github_adapter
    args, client, *_ = publication
    client.objects = seed(tmp_path).objects
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "dev/app/next")
    build = github_adapter.build_report

    def build_while_previous_group_expires(**kwargs):
        build(**kwargs)
        clean(client)
        assert not any(key.startswith(ROOT) for key in client.objects)
        assert PARENT + "index.html" in client.objects

    monkeypatch.setattr(github_adapter, "build_report", build_while_previous_group_expires)
    s3.publish_job(args, client)
    assert "archive/dev/app/next/job_3/index.html" in client.objects
    assert b"next/latest/" in client.objects["archive/dev/app/index.html"]["body"]
    assert b"dev/" in client.objects["archive/index.html"]["body"]


def test_partial_cleanup_preserves_absolute_latest(tmp_path):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    key = ROOT + "latest/index.html"
    href = f"https://reports.test/{GROUP}/job_2/"
    body = gui.REDIRECT_HTML_TEMPLATE.format(href=href).encode()
    client.add(key, body)
    clean(client)
    assert ("put", key) not in client.writes
    assert client.objects[key]["body"] == body


@pytest.mark.parametrize("marker", [None, b"", OLD.encode(), b"2026-03-01T00:00:00Z", b"files_sha256=invalid"])
def test_only_the_index_decides_expiration(tmp_path, marker):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    key = ROOT + "job_1/.modified_at"
    if marker is None:
        del client.objects[key]
    else:
        client.add(key, marker)
    client.add(ROOT + "job_2/.modified_at", OLD.encode())
    clean(client)
    assert not any(k.startswith(ROOT + "job_1/") for k in client.objects)
    assert ROOT + "job_2/index.html" in client.objects
    assert not any(k.startswith(ROOT + "job_") for k in client.reads)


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


def test_oversized_namespace_stops_cleanup(tmp_path, monkeypatch):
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


@pytest.mark.parametrize("missing", ["index.html", "widgets/summary.json", ".modified_at"])
def test_cleanup_finishes_partial_report_without_restoring_deleted_files(tmp_path, missing):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    del client.objects[ROOT + "job_1/" + missing]
    clean(client)
    assert not any(k.startswith(ROOT + "job_1/") for k in client.objects)
    assert set(embedded(client.objects[ROOT + "index.html"]["body"])["reports"]) == {"job_2"}


def test_generated_custom_assets_expire_with_their_report(publication, monkeypatch):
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
    client.add(extra, b"extra attachment")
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


def test_cleanup_expires_legacy_plugins_only_on_apply(tmp_path, capsys):
    client = seed(tmp_path, (OLD, OLD))
    client.add(ROOT + "job_1/.modified_at", OLD.encode())
    client.add(ROOT + "job_1/plugins/custom/file.js", b"plugin")
    before = deepcopy(client.objects)
    capsys.readouterr()
    clean(client, apply=False)
    assert capsys.readouterr().out.splitlines() == [f"Candidate: {GROUP}/job_1", f"Candidate: {GROUP}/job_2"]
    assert before == client.objects and not client.writes

    clean(client)
    assert not any(k.startswith(ROOT) for k in client.objects)
    assert not any(k.startswith(ROOT + "job_") for k in client.reads)


@pytest.mark.parametrize("failed", ["widgets/summary.json", ".modified_at", "index.html"])
def test_retry_finishes_interrupted_report_deletion(tmp_path, monkeypatch, failed):
    client = seed(tmp_path, (OLD, OLD, "2026-03-01T00:00:00Z"))
    prefix = ROOT + "job_1/"
    client.add(prefix + "app.js", b"asset")
    page = ROOT + "index.html"
    before = client.objects[page]
    original = client.delete_object

    def interrupt(**kwargs):
        if kwargs["Key"] == prefix + failed:
            raise RuntimeError("interrupted")
        return original(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(client, "delete_object", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            clean(client)
    assert prefix + "app.js" not in client.objects
    assert client.objects[page] == before
    assert ROOT + "job_2/index.html" in client.objects
    clean(client)
    assert not any(key.startswith((prefix, ROOT + "job_2/")) for key in client.objects)
    assert set(embedded(client.objects[page]["body"])["reports"]) == {"job_3"}


@pytest.mark.parametrize("last", [False, True])
def test_retry_skips_a_fully_deleted_report_and_finishes_the_next(tmp_path, monkeypatch, last):
    dates = (OLD, OLD) if last else (OLD, OLD, "2026-03-01T00:00:00Z")
    client = seed(tmp_path, dates)
    original = client.delete_object
    index = ROOT + "index.html"
    before = client.objects[index]

    def interrupt(**kwargs):
        if kwargs["Key"].startswith(ROOT + "job_2/"):
            raise RuntimeError("interrupted")
        return original(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(client, "delete_object", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            clean(client)
    assert not any(key.startswith(ROOT + "job_1/") for key in client.objects)
    assert client.objects[index] == before
    assert not any(op == "put" and key.endswith("index.html") for op, key in client.writes)

    client.listings.clear()
    clean(client)
    assert not any(key.startswith(ROOT + "job_1/") for key, _ in client.listings)
    if last:
        assert not any(k.startswith(ROOT) for k in client.objects)
        assert b"master/" not in client.objects[PARENT + "index.html"]["body"]
    else:
        assert set(embedded(client.objects[index]["body"])["reports"]) == {"job_3"}
        assert ROOT + "history/history.json" in client.objects


@pytest.mark.parametrize("last", [False, True])
@pytest.mark.parametrize("lost_response", [False, True])
def test_retry_after_index_write_failure_needs_no_report_backup(tmp_path, last, lost_response):
    dates = (OLD,) if last else (OLD, "2026-03-01T00:00:00Z")
    client = seed(tmp_path, dates, sibling=last)
    page = ROOT + "index.html"
    before = client.objects[page]
    client.fail_after_write = lost_response
    client.fail_key = "archive/dev/app/index.html" if last else page
    with pytest.raises(RuntimeError, match="synthetic"):
        clean(client)
    assert not any(key.startswith(ROOT + "job_1/") for key in client.objects)
    if last:
        assert not any(key.startswith(ROOT) for key in client.objects)
    elif not lost_response:
        assert client.objects[page] == before
    clean(client)
    if last:
        assert not any(key.startswith(ROOT) for key in client.objects)
        assert b"master/" not in client.objects["archive/dev/app/index.html"]["body"]
        assert "archive/dev/app/next/job_1/index.html" in client.objects
    else:
        assert set(embedded(client.objects[page]["body"])["reports"]) == {"job_2"}
        assert ROOT + "history/history.json" in client.objects


def test_retry_repairs_latest_after_report_deletion(tmp_path):
    client = seed(tmp_path, (OLD, "2026-03-01T00:00:00Z"))
    key = ROOT + "latest/index.html"
    client.add(key, gui.REDIRECT_HTML_TEMPLATE.format(href="../job_1/").encode())
    page = ROOT + "index.html"
    before = client.objects[page]
    client.fail_key = key
    with pytest.raises(RuntimeError, match="interrupted upload"):
        clean(client)
    assert not any(k.startswith(ROOT + "job_1/") for k in client.objects)
    assert client.objects[page] == before
    clean(client)
    assert b"../job_2/" in client.objects[key]["body"]
    assert set(embedded(client.objects[page]["body"])["reports"]) == {"job_2"}


@pytest.mark.parametrize("failed", ["latest/index.html", "index.html"])
def test_retry_finishes_interrupted_empty_parent_update(tmp_path, failed):
    client = seed(tmp_path)
    client.fail_key = PARENT + failed
    with pytest.raises(RuntimeError, match="interrupted upload"):
        clean(client)
    assert not any(k.startswith(ROOT) for k in client.objects)
    clean(client)
    assert b"master/" not in client.objects[PARENT + "index.html"]["body"]
    assert client.objects[PARENT + "latest/index.html"]["body"] == gui.EMPTY_LATEST
    assert b"app/" in client.objects["archive/dev/index.html"]["body"]


def test_retry_does_not_unlink_a_namespace_recreated_during_parent_read(tmp_path, monkeypatch):
    client = seed(tmp_path)
    original = deepcopy(client.objects)
    client.fail_key = PARENT + "index.html"
    with pytest.raises(RuntimeError, match="interrupted upload"):
        clean(client)
    get = client.get_object

    def recreate(**kwargs):
        response = get(**kwargs)
        if kwargs["Key"] == PARENT + "index.html":
            client.objects.update(original)
        return response

    monkeypatch.setattr(client, "get_object", recreate)
    with pytest.raises(RuntimeError, match="Parent changed"):
        clean(client)
    assert client.objects == original


def test_repeat_after_complete_namespace_removal_is_a_noop(tmp_path):
    client = seed(tmp_path)
    clean(client)
    before = deepcopy(client.objects)
    client.writes.clear()
    clean(client)
    assert client.objects == before
    assert not client.writes
