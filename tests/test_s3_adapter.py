import argparse
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import md5
from io import BytesIO
import json
import os

import boto3
from botocore.exceptions import ClientError
from botocore.stub import Stubber
import pytest

import generate_index as gui
import s3_adapter as s3


class MemoryS3:
    """An isolated object store with real conditional-write semantics."""

    def __init__(self):
        self.objects = {}
        self.reads = []
        self.writes = []
        self.listings = []
        self.fail_key = None
        self.fail_after_write = False

    def add(self, key, body, **headers):
        self.objects[key] = {"body": body, "ETag": '"' + md5(body).hexdigest() + '"',
                             "Size": len(body), "LastModified": datetime(2026, 10, 26, tzinfo=UTC),
                             **headers}

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, *, Bucket, Prefix, Delimiter=None):
        assert Bucket == "reports"
        self.listings.append((Prefix, Delimiter))
        items = [{"Key": key, **{k: v for k, v in value.items() if k != "body"}}
                 for key, value in sorted(self.objects.items()) if key.startswith(Prefix)]
        entries = []
        folders = set()
        for item in items:
            suffix = item["Key"][len(Prefix):]
            if Delimiter and Delimiter in suffix:
                folders.add(Prefix + suffix.split(Delimiter, 1)[0] + Delimiter)
            else:
                entries.append(("Contents", item))
        entries.extend(("CommonPrefixes", {"Prefix": name}) for name in sorted(folders))
        for offset in range(0, len(entries), 2):
            page = {}
            for kind, item in entries[offset:offset + 2]:
                page.setdefault(kind, []).append(item)
            yield page

    def get_object(self, *, Bucket, Key, IfMatch=None):
        assert Bucket == "reports"
        self.reads.append(Key)
        self.require_object(Key)
        self.check_condition(Key, IfMatch=IfMatch)
        item = self.objects[Key]
        return {**{k: v for k, v in item.items() if k != "body"},
                "ContentLength": len(item["body"]), "Body": BytesIO(item["body"])}

    def require_object(self, key):
        if key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"},
                               "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject")

    def head_object(self, *, Bucket, Key, IfMatch=None):
        assert Bucket == "reports"
        self.require_object(Key)
        self.check_condition(Key, IfMatch=IfMatch)
        return {k: v for k, v in self.objects[Key].items() if k != "body"}

    def check_condition(self, Key, IfMatch=None, IfNoneMatch=None):
        item = self.objects.get(Key)
        if ((IfNoneMatch == "*" and item is not None)
                or (IfMatch is not None and (item is None or item["ETag"] != IfMatch))):
            raise ClientError({"Error": {"Code": "PreconditionFailed"},
                               "ResponseMetadata": {"HTTPStatusCode": 412}}, "ConditionalWrite")

    def put_object(self, *, Bucket, Key, Body, IfMatch=None, IfNoneMatch=None, **headers):
        assert Bucket == "reports"
        self.check_condition(Key, IfMatch, IfNoneMatch)
        should_fail = self.fail_key == Key
        if should_fail:
            self.fail_key = None
            if not self.fail_after_write:
                raise RuntimeError("synthetic interrupted upload")
        self.add(Key, Body, **headers)
        self.writes.append(("put", Key))
        if should_fail:
            raise RuntimeError("synthetic lost upload response")
        return {"ETag": self.objects[Key]["ETag"]}

    def delete_object(self, *, Bucket, Key, IfMatch):
        assert Bucket == "reports"
        self.check_condition(Key, IfMatch=IfMatch)
        self.objects.pop(Key, None)
        self.writes.append(("delete", Key))
        return {}


@pytest.fixture
def store():
    client = MemoryS3()
    for group, name in (("dev/qa-python/qa-mdsp-latest", "2026-10-26_09-00-00"),
                        ("dev/another-project/feature", "job_123"),
                        ("rc/qa-python/rank", "run-blue")):
        root = f"archive/{group}/{name}"
        client.add(root + "/index.html", b"original allure report")
        client.add(root + "/data/attachments/log.txt", b"never download this attachment")
        client.add(root + "/executor.json", b'{"reportUrl":"preserve"}')
        if name != "run-blue":
            client.add(root + "/widgets/summary.json", b'{"statistic":{"passed":5,"total":5}}')
    client.add("archive/dev/qa-python/qa-mdsp-latest/.history/history.json", b"preserve history")
    client.add("archive/index.html", b"old directory index", ContentType="text/html",
               CacheControl="max-age=90", Metadata={"owner": "qa"})
    client.add("outside/untouched.txt", b"another prefix")
    return client


def prepare(tmp_path, store):
    return s3.prepare(argparse.Namespace(s3_uri="s3://reports/archive/",
                                         public_url="https://reports.test/independent/base/",
                                         output_dir=str(tmp_path / "preview"), public_title="QA reports"), store)


def test_partial_history_does_not_create_a_report_in_preview(tmp_path, store):
    store.add("archive/dev/another-project/feature/job_999/history/history.json", b"{}")
    preview = prepare(tmp_path, store)
    group = preview.public / "dev/another-project/feature"
    assert "job_999" not in (group / "index.html").read_text()
    assert "job_123/" in (group / "latest/index.html").read_text()


def test_preview_reads_only_metadata_and_replaced_indexes_and_never_writes(tmp_path, store):
    before = deepcopy(store.objects)
    preview = prepare(tmp_path, store)
    assert store.objects == before
    assert store.writes == []
    assert all(key.endswith(("widgets/summary.json", ".modified_at"))
               or key == "archive/index.html" for key in store.reads)
    assert all("attachments" not in key and ".history" not in key for key in store.reads)
    assert "index.html" in preview.pages
    assert preview.versions["index.html"] == before["archive/index.html"]["ETag"]
    assert "dev/index.html" in preview.pages and "dev/index.html" not in preview.versions
    assert "rc/qa-python/rank/run-blue" in preview.reports
    assert "dev/another-project/feature/job_123" in preview.reports
    assert 'class="hero"' not in (preview.public / "index.html").read_text()
    alias = preview.public / "dev/qa-python/qa-mdsp-latest/latest/index.html"
    assert "https://reports.test/independent/base/dev/qa-python/qa-mdsp-latest/2026-10-26_09-00-00/" in alias.read_text()


def test_publish_updates_navigation_and_preserves_reports(tmp_path, store):
    before = deepcopy(store.objects)
    preview = prepare(tmp_path, store)
    s3.publish_navigation(preview, store)
    assert store.objects["archive/index.html"]["ContentType"] == "text/html; charset=utf-8"
    for key, item in before.items():
        if key != "archive/index.html":
            assert store.objects[key] == item


def test_publish_sets_missing_cache_header_when_html_bytes_did_not_change(tmp_path, store):
    first = prepare(tmp_path, store)
    store.add("archive/index.html", (first.public / "index.html").read_bytes(),
               ContentType=s3.HTML_HEADERS["ContentType"])
    s3.publish_navigation(prepare(tmp_path / "second", store), store)
    assert store.objects["archive/index.html"]["CacheControl"] == s3.HTML_HEADERS["CacheControl"]


@pytest.mark.parametrize("change", ["new-report", "navigation", "summary"])
def test_stale_preview_refuses_to_publish_before_any_index_is_changed(tmp_path, store, change):
    preview = prepare(tmp_path, store)
    key = {"new-report": "archive/dev/qa-python/new/2026-10-26_10-00-00/index.html",
           "navigation": "archive/index.html",
           "summary": "archive/dev/qa-python/qa-mdsp-latest/2026-10-26_09-00-00/widgets/summary.json"}[change]
    store.add(key, b"changed by another job")
    before = deepcopy(store.objects)
    with pytest.raises(RuntimeError, match="changed"):
        s3.publish_navigation(preview, store)
    assert store.objects == before
    assert all(key in {"archive/" + s3.LOCK_NAME, "archive/" + s3.PARENT_LOCK} for _, key in store.writes)


@pytest.mark.parametrize("timeout", [0, 3])
def test_busy_lock_times_out_without_taking_over(tmp_path, store, monkeypatch, timeout):
    preview = prepare(tmp_path, store)
    store.add("archive/" + s3.LOCK_NAME, b"another publisher")
    before = deepcopy(store.objects)
    waits = []
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", str(timeout))
    monkeypatch.setattr(s3, "monotonic", lambda: sum(waits))
    monkeypatch.setattr(s3, "sleep", waits.append)
    with pytest.raises(TimeoutError, match=f"Timed out after {timeout}s"):
        s3.publish_navigation(preview, store)
    assert sum(waits) == timeout
    assert store.objects == before
    assert not store.writes


@pytest.mark.parametrize("timeout", ["-1", "later"])
def test_invalid_lock_timeout_is_rejected_before_writing(store, monkeypatch, timeout):
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", timeout)
    with pytest.raises(ValueError, match="ALLURE_HISTORY_S3_LOCK_TIMEOUT"):
        with s3.publish_lock(store, "reports", "archive/"):
            pytest.fail("invalid timeout accepted")
    assert not store.writes


def test_navigation_waits_for_active_group_before_validating_preview(tmp_path, store, monkeypatch):
    preview = prepare(tmp_path, store)
    marker = "archive/" + s3.GROUP_LOCKS + "dev/qa-python/qa-mdsp-latest"
    store.add(marker, b"active")
    before = deepcopy(store.objects)
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "0")
    with pytest.raises(TimeoutError):
        s3.publish_navigation(preview, store)
    assert store.objects == before

    def complete_job(seconds):
        assert "archive/" + s3.LOCK_NAME in store.objects
        store.add("archive/index.html", b"new navigation")
        store.delete_object(Bucket="reports", Key=marker, IfMatch=store.objects[marker]["ETag"])

    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "5")
    monkeypatch.setattr(s3, "sleep", complete_job)
    with pytest.raises(RuntimeError, match="changed"):
        s3.publish_navigation(preview, store)
    assert store.objects["archive/index.html"]["body"] == b"new navigation"


def test_only_archive_lock_keys_are_excluded_from_inventory(store):
    report = "archive/dev/qa-python/qa-mdsp-latest/job_123/"
    attachment = s3.LOCK_DIR + "/groups/attachment"
    store.add(report + attachment, b"report data")
    store.add("archive/" + s3.GROUP_LOCKS + "other", b"publisher")
    store.add("archive/" + s3.PARENT_LOCK, b"registration")
    objects = s3.inventory(store, "reports", "archive/", root=True)
    assert not any(key.startswith(s3.LOCK_DIR + "/") for key in objects)
    assert attachment in s3.inventory(store, "reports", report)


def test_lock_does_not_retry_permission_errors(store, monkeypatch):
    def denied(**kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied"},
                           "ResponseMetadata": {"HTTPStatusCode": 403}}, "PutObject")

    monkeypatch.setattr(store, "put_object", denied)
    monkeypatch.setattr(s3, "sleep", lambda _: pytest.fail("retried AccessDenied"))
    with pytest.raises(ClientError, match="AccessDenied"):
        with s3.publish_lock(store, "reports", "archive/"):
            pytest.fail("lock not acquired")


@pytest.mark.parametrize("after_write", [False, True])
def test_interrupted_refresh_releases_locks_and_retries_from_a_fresh_preview(tmp_path, store, after_write):
    preview = prepare(tmp_path, store)
    store.fail_key = "archive/" + preview.pages[2]
    store.fail_after_write = after_write
    with pytest.raises(RuntimeError, match="synthetic"):
        s3.publish_navigation(preview, store)
    assert "archive/" + s3.LOCK_NAME not in store.objects
    assert "archive/" + s3.PARENT_LOCK not in store.objects

    retry = prepare(tmp_path / "retry", store)
    assert preview.pages[0] not in retry.pages
    assert (preview.pages[2] not in retry.pages) == after_write
    s3.publish_navigation(retry, store)
    for key in preview.pages:
        assert store.objects["archive/" + key]["body"] == (retry.public / key).read_bytes()


@pytest.mark.parametrize("key", ["archive/../../escape/index.html", "archive/a\\b/index.html"])
def test_unsafe_s3_paths_are_rejected_before_local_files_are_written(tmp_path, store, key):
    store.add(key, b"bad key")
    with pytest.raises(ValueError, match="Unsafe relative"):
        prepare(tmp_path, store)
    assert not (tmp_path / "escape").exists()
    assert store.writes == []


@pytest.mark.parametrize("recursive", ["true", "false"])
@pytest.mark.parametrize("name", ["2026-10-26_09-00-00", "job_named"])
def test_s3_scope_cannot_be_an_existing_report_itself(tmp_path, store, name, recursive):
    store.add(f"archive/{name}/index.html", b"report")
    before = deepcopy(store.objects)
    args = argparse.Namespace(s3_uri=f"s3://reports/archive/{name}", path="/", recursive=recursive,
                              public_url="https://reports.test/report", output_dir=str(tmp_path / "preview"),
                              public_title="QA reports")
    with pytest.raises(ValueError, match="navigation root"):
        s3.prepare(args, store)
    assert store.objects == before
    assert store.reads == [] and store.writes == []


def test_empty_neighbour_groups_are_retained_in_navigation(tmp_path, store):
    store.add("archive/dev/another-project/empty/index.html", b"old empty-group index")
    store.add("archive/dev/history-only/.history/history.json", b"history")
    preview = prepare(tmp_path, store)
    assert (preview.public / "dev/another-project/empty/index.html").exists()
    assert (preview.public / "dev/history-only/index.html").exists()


def test_refresh_hides_first_upload_until_the_report_has_an_entry_page(tmp_path, store):
    store.add("archive/dev/new/browser/job_9/data/log.txt", b"in progress")
    store.add("archive/dev/new/browser/history/history.json", b"{}")
    store.add("archive/dev/existing/history/history.json", b"{}")
    preview = prepare(tmp_path, store)
    assert not (preview.public / "dev/new").exists()
    assert (preview.public / "dev/existing/index.html").exists()


def test_concurrent_change_between_preflight_and_put_is_not_overwritten(tmp_path, store, monkeypatch):
    preview = prepare(tmp_path, store)
    real_put = store.put_object

    def racing_put(**kwargs):
        if kwargs["Key"] == "archive/index.html":
            store.add("archive/index.html", b"concurrent publisher")
        return real_put(**kwargs)

    monkeypatch.setattr(store, "put_object", racing_put)
    with pytest.raises(ClientError, match="PreconditionFailed"):
        s3.publish_navigation(preview, store)
    assert store.objects["archive/index.html"]["body"] == b"concurrent publisher"
    assert "archive/" + s3.LOCK_NAME not in store.objects


def test_botocore_supports_conditional_lock_acquisition_and_release(monkeypatch):
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    client = boto3.Session().client("s3", region_name="us-east-1", endpoint_url="https://unused.test",
                                    aws_access_key_id="synthetic", aws_secret_access_key="synthetic")
    monkeypatch.setattr(s3, "uuid4", lambda: argparse.Namespace(hex="owner"))
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "10")
    monkeypatch.setattr(s3, "sleep", lambda _: None)
    request = {"Bucket": "reports", "Key": "archive/" + s3.LOCK_NAME,
               "Body": b"owner", "IfNoneMatch": "*"}
    with Stubber(client) as stub:
        stub.add_client_error("put_object", "ConditionalRequestConflict", http_status_code=409,
                              expected_params=request)
        stub.add_response("put_object", {"ETag": '"lock-etag"'}, request)
        stub.add_response("delete_object", {},
                          {"Bucket": "reports", "Key": "archive/" + s3.LOCK_NAME,
                           "IfMatch": '"lock-etag"'})
        with s3.publish_lock(client, "reports", "archive/"):
            pass
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("uri", ["s3://reports//", "s3://reports//archive",
                                  "s3://reports/archive//", "s3://reports/archive//dev",
                                  "\ns3://reports/archive", "s3://reports/arch\tive"])
def test_s3_location_does_not_silently_change_the_requested_prefix(uri):
    with pytest.raises(ValueError):
        s3.storage_location(uri)


def test_custom_layout_preserves_keys_and_encodes_only_the_public_links(tmp_path, store):
    root = "archive/teams/QA reports/release+1/проверка"
    store.add(root + "/index.html", b"original report")
    store.add(root + "/widgets/summary.json", b'{"time":{"start":1000}}')
    before = deepcopy(store.objects)
    preview = prepare(tmp_path, store)
    assert "teams/QA reports/release+1/проверка" in preview.reports
    html = (preview.public / "teams/QA reports/release+1/index.html").read_text()
    assert "https://reports.test/independent/base/teams/QA%20reports/release%2B1/%D0%BF" in html
    s3.publish_navigation(preview, store)
    assert store.objects[root + "/index.html"] == before[root + "/index.html"]
    assert "archive/teams/QA reports/release+1/index.html" in store.objects


def test_cli_uses_standard_endpoint_region_credentials_and_addressing_config(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("AWS_"):
            monkeypatch.delenv(name)
    config = tmp_path / "config"
    config.write_text("[default]\nregion = us-east-1\ns3 =\n    addressing_style = path\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials-file"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "synthetic-access-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic-secret")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://storage.example.test")
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)

    def inspect_client(args, client):
        assert client.meta.endpoint_url == "https://storage.example.test"
        assert client.meta.region_name == "us-east-1"
        assert client.meta.config.s3["addressing_style"] == "path"
        url = client.generate_presigned_url("get_object", Params={"Bucket": "reports", "Key": "key"})
        assert url.startswith("https://storage.example.test/reports/key?")
        assert "synthetic-access-key" in url

    monkeypatch.setattr(s3, "prepare", inspect_client)
    assert s3.main(["index", "--s3-uri", "s3://reports/team", "--public-url",
                    "https://reports.example.test", "--output-dir", str(tmp_path / "preview")]) == 0


@pytest.mark.parametrize("change", ["delete", "replace"])
@pytest.mark.parametrize("page", ["latest/index.html", "index.html"])
def test_publish_validates_unchanged_navigation_too(tmp_path, store, change, page):
    s3.publish_navigation(prepare(tmp_path, store), store)
    store.add("archive/new/job_1/index.html", b"report")
    preview = prepare(tmp_path / "second", store)
    alias = "dev/another-project/feature/" + page
    assert alias not in preview.pages
    if change == "delete":
        del store.objects["archive/" + alias]
    else:
        store.add("archive/" + alias, b"changed")
    before = deepcopy(store.objects)
    with pytest.raises(RuntimeError, match="changed"):
        s3.publish_navigation(preview, store)
    assert store.objects == before


def test_group_locks_are_independent_and_invisible_to_inventory(store, monkeypatch):
    from pathlib import Path
    from s3_tree import directory_listing

    monkeypatch.setenv("ALLURE_HISTORY_LOCK_TIMEOUT", "0")
    prefix = "archive/"
    before = s3.inventory(store, "reports", prefix, root=True)
    listing = directory_listing(store, "reports", prefix, root=True)
    with s3.publish_lock(store, "reports", prefix, group=Path("dev/a")):
        with s3.publish_lock(store, "reports", prefix, group=Path("dev/b")):
            assert s3.inventory(store, "reports", prefix, root=True) == before
            assert directory_listing(store, "reports", prefix, root=True) == listing
            with pytest.raises(TimeoutError):
                with s3.publish_lock(store, "reports", prefix, group=Path("dev/a")):
                    pytest.fail("acquired occupied group lock")
    assert s3.inventory(store, "reports", prefix, root=True) == before


def test_busy_lock_waits_for_release_and_cannot_delete_a_new_owner(store, monkeypatch):
    key = "archive/" + s3.LOCK_NAME
    store.add(key, b"busy")
    monkeypatch.setenv("ALLURE_HISTORY_LOCK_TIMEOUT", "1")
    monkeypatch.setattr(s3, "sleep", lambda delay: store.objects.pop(key))
    with pytest.raises(ClientError, match="PreconditionFailed"):
        with s3.publish_lock(store, "reports", "archive/"):
            store.add(key, b"new owner")
    assert store.objects[key]["body"] == b"new owner"


def test_lock_deadline_stops_retries_without_takeover(store, monkeypatch):
    key = "archive/" + s3.LOCK_NAME
    store.add(key, b"busy")
    monkeypatch.setenv("ALLURE_HISTORY_LOCK_TIMEOUT", "2")
    clock = iter([0, 0.5, 2])
    monkeypatch.setattr(s3, "monotonic", lambda: next(clock))
    delays = []
    monkeypatch.setattr(s3, "sleep", delays.append)
    calls = []
    put = store.put_object

    def count_attempts(**kwargs):
        calls.append(kwargs["Key"])
        return put(**kwargs)

    monkeypatch.setattr(store, "put_object", count_attempts)
    with pytest.raises(TimeoutError):
        with s3.publish_lock(store, "reports", "archive/"):
            pytest.fail("acquired occupied lock")
    assert delays == [1]
    assert calls == [key]
    assert store.objects[key]["body"] == b"busy"
    assert not store.writes


def test_refresh_migrates_legacy_cache(tmp_path, store):
    cache = "archive/.allure-history-navigation.json"
    store.add(cache, b'{"version":1,"modified_at":"","latest":null}', **s3.navigation_headers(cache))
    before = deepcopy(store.objects)
    preview = prepare(tmp_path, store)
    assert store.objects == before
    assert preview.deletions == [gui.NAVIGATION_METADATA_FILENAME]
    s3.publish_navigation(preview, store)
    assert cache not in store.objects
    assert b'id="allure-navigation"' in store.objects["archive/index.html"]["body"]


def test_refresh_after_lost_legacy_delete_response_keeps_the_migrated_page(tmp_path, store, monkeypatch):
    cache = "archive/.allure-history-navigation.json"
    store.add(cache, b'{"version":1,"modified_at":"","latest":null}', **s3.navigation_headers(cache))
    delete = store.delete_object

    def lose_response(**kwargs):
        delete(**kwargs)
        if kwargs["Key"] == cache:
            raise RuntimeError("lost delete response")

    monkeypatch.setattr(store, "delete_object", lose_response)
    with pytest.raises(RuntimeError, match="lost delete"):
        s3.publish_navigation(prepare(tmp_path, store), store)
    assert cache not in store.objects
    assert b'id="allure-navigation"' in store.objects["archive/index.html"]["body"]
    before = deepcopy(store.objects)
    s3.publish_navigation(prepare(tmp_path / "retry", store), store)
    assert store.objects == before


def test_refresh_does_not_migrate_an_unchanged_page(tmp_path, store):
    s3.publish_navigation(prepare(tmp_path, store), store)
    cache = "archive/.allure-history-navigation.json"
    store.add(cache, b'{"version":1,"modified_at":"","latest":null}', **s3.navigation_headers(cache))
    preview = prepare(tmp_path / "second", store)
    assert not preview.pages and not preview.deletions


def test_refresh_preserves_reowned_json_even_if_etag_is_unchanged(tmp_path, store):
    cache = "archive/.allure-history-navigation.json"
    body = b'{"version":1,"modified_at":"","latest":null}'
    store.add(cache, body, **s3.navigation_headers(cache))
    preview = prepare(tmp_path, store)
    store.add(cache, body, **s3.navigation_headers(cache), Metadata={"owner": "other"})
    with pytest.raises(RuntimeError, match="changed"):
        s3.publish_navigation(preview, store)
    assert ("delete", cache) not in store.writes
    assert store.objects[cache]["Metadata"] == {"owner": "other"}


def scoped(tmp_path, store, target, recursive="false", directory="preview"):
    return s3.prepare(argparse.Namespace(s3_uri="s3://reports/archive", public_url="https://reports.test",
                                         public_title="Reports", output_dir=str(tmp_path / directory),
                                         path=target, recursive=recursive), store)


@pytest.mark.parametrize("target", ["", "  ", "../project", "dev/*", "/dev", "dev/latest",
                                     "dev/b/job_12", "dev/../bad", "dev//a", "dev/evil\\x"])
def test_scoped_refresh_rejects_bad_path_before_storage(tmp_path, store, target):
    with pytest.raises(ValueError):
        scoped(tmp_path, store, target)
    assert not store.writes and not store.reads and not store.listings


def test_point_refresh_reads_and_writes_only_the_project_level(tmp_path, store, monkeypatch):
    store.add("archive/dev/qa-python/master/job_4/index.html", b"report")
    store.add("archive/dev/qa-python/main/job_5/index.html", b"report")
    s3.publish_navigation(scoped(tmp_path, store, "dev/qa-python", "true", directory="seed"), store)
    monkeypatch.setenv("ALLURE_DEFAULT_NS", "main")
    store.listings.clear()
    store.reads.clear()
    store.writes.clear()
    preview = scoped(tmp_path, store, "dev/qa-python")
    store.add("archive/unrelated/surprise", b"unrelated edit")
    s3.publish_navigation(preview, store)
    assert b"../main/latest/" in store.objects["archive/dev/qa-python/latest/index.html"]["body"]
    assert store.listings == [("archive/dev/qa-python/", "/")] * 2
    assert not any("/main/" in k or "/master/" in k for k in store.reads)
    assert all(k.startswith("archive/dev/qa-python/") or k == "archive/" + s3.PARENT_LOCK for _, k in store.writes)
    assert store.objects["archive/unrelated/surprise"]["body"] == b"unrelated edit"


def test_scoped_refresh_recurses_in_just_the_selected_tree(tmp_path, store):
    preview = scoped(tmp_path, store, "dev/qa-python", "true")
    s3.publish_navigation(preview, store)
    assert all(p.startswith("archive/dev/qa-python/") for p, _ in store.listings)
    assert "archive/dev/qa-python/qa-mdsp-latest/index.html" in store.objects
    assert "archive/dev/index.html" not in store.objects
    assert store.objects["archive/index.html"]["body"] == b"old directory index"
    assert all(k.startswith("archive/dev/qa-python/") for k in store.reads)


def test_scoped_refresh_can_finish_when_maintenance_starts_between_groups(tmp_path, store, monkeypatch):
    store.add("archive/dev/app/master/job_1/index.html", b"report")
    store.add("archive/dev/app/main/job_2/index.html", b"report")
    preview = scoped(tmp_path, store, "dev/app", "true")
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "0")
    gate = "archive/" + s3.LOCK_NAME
    head = store.head_object

    def start_maintenance(**kwargs):
        try:
            return head(**kwargs)
        finally:
            if kwargs["Key"] == gate:
                store.add(gate, b"maintenance")

    monkeypatch.setattr(store, "head_object", start_maintenance)
    s3.publish_navigation(preview, store)
    assert store.objects[gate]["body"] == b"maintenance"
    assert all(f"archive/dev/app/{name}/index.html" in store.objects for name in ("master", "main"))


def test_point_namespace_and_explicit_root(tmp_path, store):
    preview = scoped(tmp_path, store, "dev/another-project/feature")
    s3.publish_navigation(preview, store)
    assert b"job_123" in store.objects["archive/dev/another-project/feature/index.html"]["body"]
    assert all(p.startswith("archive/dev/another-project/feature/") for p, _ in store.listings)
    store.listings.clear()
    preview = scoped(tmp_path, store, "/", directory="root")
    s3.publish_navigation(preview, store)
    assert set(store.listings) == {("archive/", "/")}
    assert "archive/dev/index.html" not in store.objects


def test_refresh_will_not_replace_an_active_namespace(tmp_path, store, monkeypatch):
    from pathlib import Path
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "0")
    group = "dev/another-project/feature"
    preview = scoped(tmp_path, store, group)
    with s3.publish_lock(store, "reports", "archive/", group=Path(group)):
        before = deepcopy(store.objects)
        with pytest.raises(TimeoutError):
            s3.publish_navigation(preview, store)
        assert store.objects == before
    s3.publish_navigation(preview, store)
    assert "archive/" + group + "/index.html" in store.objects


def test_recursive_refresh_preserves_each_project_default(tmp_path, store, monkeypatch):
    for name in ("master", "main"):
        store.add(f"archive/dev/app/{name}/job_8/index.html", b"report")
    monkeypatch.setenv("ALLURE_DEFAULT_NS", "main")
    preview = scoped(tmp_path, store, "dev/app", "true")
    s3.publish_navigation(preview, store)
    monkeypatch.setenv("ALLURE_DEFAULT_NS", "master")
    preview = scoped(tmp_path, store, "dev", "true", directory="refresh")
    s3.publish_navigation(preview, store)
    assert b"../main/latest/" in store.objects["archive/dev/app/latest/index.html"]["body"]
    assert b"app/latest/" in store.objects["archive/dev/index.html"]["body"]


def test_point_refresh_of_missing_primary_clears_previous_redirect(tmp_path, store, monkeypatch):
    store.add("archive/dev/app/master/job_1/index.html", b"report")
    s3.publish_navigation(scoped(tmp_path, store, "dev/app", "true"), store)
    alias = "archive/dev/app/latest/index.html"
    assert b"../master/latest/" in store.objects[alias]["body"]
    monkeypatch.setenv("ALLURE_DEFAULT_NS", "absent")
    preview = scoped(tmp_path, store, "dev/app", directory="repair")
    s3.publish_navigation(preview, store)
    assert b"No reports yet" in store.objects[alias]["body"]
    assert b"refresh" not in store.objects[alias]["body"]


@pytest.mark.parametrize("mixed", [False, True])
def test_refresh_preserves_project_shortcut_without_diagnosing_children(tmp_path, store, mixed):
    store.add("archive/dev/app/master/job_1/index.html", b"report")
    if mixed:
        store.add("archive/dev/master/job_2/index.html", b"direct report")
    s3.publish_navigation(scoped(tmp_path, store, "dev", "true"), store)
    key = "archive/dev/index.html"
    assert b'href="app/latest/"' in store.objects[key]["body"]
    store.listings.clear()
    store.reads.clear()
    s3.publish_navigation(scoped(tmp_path, store, "dev", directory="point"), store)
    assert b'href="app/latest/"' in store.objects[key]["body"]
    assert set(store.listings) == {("archive/dev/", "/")}
    assert store.reads == [key] or set(store.reads) == {key, "archive/dev/latest/index.html"}


def test_parent_point_refresh_does_not_link_an_active_upload(tmp_path, store):
    from pathlib import Path
    group = Path("dev/app/master")
    with s3.publish_lock(store, "reports", "archive/", group=group):
        store.add("archive/dev/app/master/job_1/data/partial", b"in progress")
        preview = scoped(tmp_path, store, "dev/app")
        before = deepcopy(store.objects)
        with pytest.raises(RuntimeError, match="Publication in progress"):
            s3.publish_navigation(preview, store)
        assert before == store.objects
        assert not any(key.startswith("archive/dev/app/master/") for key in store.reads)


def test_point_refresh_never_invents_missing_latest_in_a_mixed_directory(tmp_path, store):
    store.add("archive/dev/app/feature/job_1/index.html", b"feature")
    store.add("archive/dev/master/job_2/index.html", b"master")
    s3.publish_navigation(scoped(tmp_path, store, "dev", "true"), store)
    s3.publish_navigation(scoped(tmp_path, store, "dev", directory="point"), store)
    html = store.objects["archive/dev/index.html"]["body"]
    assert b'href="app/"' in html and b'href="master/latest/"' in html
    assert b'href="app/latest/"' not in html
    assert "archive/dev/app/latest/index.html" not in store.objects


def test_failed_upload_disappears_between_preview_and_lock_check(tmp_path, store, monkeypatch):
    from pathlib import Path
    key = "archive/dev/app/master/job_1/data/partial"
    store.add(key, b"upload")
    preview = scoped(tmp_path, store, "dev/app")
    head = store.head_object
    lock = s3.group_lock_key("archive/", Path("dev/app/master"))

    def finished(**kwargs):
        if kwargs["Key"] == lock:
            store.objects.pop(key)
        return head(**kwargs)

    monkeypatch.setattr(store, "head_object", finished)
    with pytest.raises(RuntimeError, match="Source tree changed"):
        s3.publish_navigation(preview, store)
    assert "archive/dev/app/index.html" not in store.objects


def test_point_refresh_does_not_guess_a_redirect_from_names_or_markup(tmp_path, store):
    store.add("archive/dev/app/master/job_1/index.html", b"report")
    store.add("archive/dev/app/index.html", b'<a class="latest-report-link" href="master/latest/">')
    s3.publish_navigation(scoped(tmp_path, store, "dev/app"), store)
    assert b"master/latest/" not in store.objects["archive/dev/app/index.html"]["body"]
    assert "archive/dev/app/latest/index.html" not in store.objects
    assert not any("/master/" in key for key in store.reads)


def test_point_refresh_will_not_erase_a_legacy_report_row(tmp_path, store):
    s3.publish_navigation(scoped(tmp_path, store, "rc/qa-python/rank", "true"), store)
    before = deepcopy(store.objects)
    with pytest.raises(ValueError, match="recursive"):
        scoped(tmp_path, store, "rc/qa-python/rank", directory="point")
    assert before == store.objects


def test_scoped_override_does_not_change_default_for_unindexed_descendants(tmp_path, store, monkeypatch):
    for group in ("dev/main", "dev/app/master", "dev/app/main"):
        store.add(f"archive/{group}/job_1/index.html", b"report")
    monkeypatch.setenv("ALLURE_DEFAULT_NS", "main")
    s3.publish_navigation(scoped(tmp_path, store, "dev", "true"), store)
    assert b"../main/latest/" in store.objects["archive/dev/latest/index.html"]["body"]
    assert b"../master/latest/" in store.objects["archive/dev/app/latest/index.html"]["body"]


@pytest.mark.parametrize("recursive", ["true", "false"])
@pytest.mark.parametrize("name", ["job_named", "2025-01-02_00-00-00", "2025-01-02_00-00-00-abcd"])
def test_refresh_stops_at_report_names(tmp_path, store, name, recursive):
    root = "archive/dev/app"
    previous = {"version": 1, "reports": {}, "links": {name: "namespace"}}
    store.add(f"{root}/index.html", (gui.NAVIGATION_TAG + json.dumps(previous) + "</script>").encode())
    store.add(f"{root}/{name}/index.html", b"allure")
    store.add(f"{root}/{name}/job_5/index.html", b"asset")
    store.add(f"{root}/job_partial/job_6/index.html", b"upload")

    preview = scoped(tmp_path, store, "dev/app", recursive)
    assert preview.reports == [f"dev/app/{name}"]
    s3.publish_navigation(preview, store)
    page = store.objects[f"{root}/index.html"]["body"]
    assert name not in json.loads(gui.read_inline(BytesIO(page))).get("links", {})
    assert f"/{name}/".encode() in store.objects[f"{root}/latest/index.html"]["body"]
    assert store.objects[f"{root}/{name}/index.html"]["body"] == b"allure"
    assert f"{root}/{name}/latest/index.html" not in store.objects
    assert f"{root}/job_partial/index.html" not in store.objects
    assert not any(key.startswith(f"{root}/{name}/") for key in store.reads)


def test_point_refresh_excludes_unfinished_reports_from_child_groups(tmp_path, store):
    store.add("archive/dev/app/job_partial/job_5/index.html", b"asset")
    store.add("archive/dev/app/master/job_1/index.html", b"report")
    preview = scoped(tmp_path, store, "dev/app")
    assert preview.children == ["dev/app/master"]
