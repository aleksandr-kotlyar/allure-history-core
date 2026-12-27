import argparse
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import md5
from io import BytesIO
import os

import boto3
from botocore.exceptions import ClientError
from botocore.stub import Stubber
import pytest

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
    return MemoryS3()


@pytest.mark.parametrize("timeout", [0, 3])
def test_busy_lock_times_out_without_taking_over(store, monkeypatch, timeout):
    store.add("archive/" + s3.PARENT_LOCK, b"another publisher")
    before = deepcopy(store.objects)
    waits = []
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", str(timeout))
    monkeypatch.setattr(s3, "monotonic", lambda: sum(waits))
    monkeypatch.setattr(s3, "sleep", waits.append)
    with pytest.raises(TimeoutError, match=f"Timed out after {timeout}s"):
        with s3.publish_lock(store, "reports", "archive/" + s3.PARENT_LOCK):
            pytest.fail("acquired occupied lock")
    assert sum(waits) == timeout
    assert store.objects == before
    assert not store.writes


@pytest.mark.parametrize("timeout", ["-1", "later"])
def test_invalid_lock_timeout_is_rejected_before_writing(store, monkeypatch, timeout):
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", timeout)
    with pytest.raises(ValueError, match="ALLURE_HISTORY_S3_LOCK_TIMEOUT"):
        with s3.publish_lock(store, "reports", "archive/" + s3.PARENT_LOCK):
            pytest.fail("invalid timeout accepted")
    assert not store.writes


def test_only_archive_locks_are_hidden_from_root_listing(store):
    report = "archive/dev/qa-python/qa-mdsp-latest/job_123/"
    attachment = s3.LOCK_DIR + "/groups/attachment"
    store.add(report + attachment, b"report data")
    store.add("archive/" + s3.GROUP_LOCKS + "other", b"publisher")
    store.add("archive/" + s3.PARENT_LOCK, b"registration")
    _, folders = s3.directory_listing(store, "reports", "archive/", root=True)
    assert folders == {"dev"}
    assert attachment in s3.inventory(store, "reports", report)


def test_lock_does_not_retry_permission_errors(store, monkeypatch):
    def denied(**kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied"},
                           "ResponseMetadata": {"HTTPStatusCode": 403}}, "PutObject")

    monkeypatch.setattr(store, "put_object", denied)
    monkeypatch.setattr(s3, "sleep", lambda _: pytest.fail("retried AccessDenied"))
    with pytest.raises(ClientError, match="AccessDenied"):
        with s3.publish_lock(store, "reports", "archive/" + s3.PARENT_LOCK):
            pytest.fail("lock not acquired")


@pytest.mark.parametrize("key", ["archive/../../escape/index.html", "archive/a\\b/index.html"])
def test_inventory_rejects_unsafe_s3_paths(store, key):
    store.add(key, b"bad key")
    with pytest.raises(ValueError, match="Unsafe relative"):
        s3.inventory(store, "reports", "archive/")
    assert store.writes == []


def test_botocore_supports_conditional_lock_acquisition_and_release(monkeypatch):
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    client = boto3.Session().client("s3", region_name="us-east-1", endpoint_url="https://unused.test",
                                    aws_access_key_id="synthetic", aws_secret_access_key="synthetic")
    monkeypatch.setattr(s3, "uuid4", lambda: argparse.Namespace(hex="owner"))
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "10")
    monkeypatch.setattr(s3, "sleep", lambda _: None)
    request = {"Bucket": "reports", "Key": "archive/" + s3.PARENT_LOCK,
               "Body": b"owner", "IfNoneMatch": "*"}
    with Stubber(client) as stub:
        stub.add_client_error("put_object", "ConditionalRequestConflict", http_status_code=409,
                              expected_params=request)
        stub.add_response("put_object", {"ETag": '"lock-etag"'}, request)
        stub.add_response("delete_object", {},
                          {"Bucket": "reports", "Key": "archive/" + s3.PARENT_LOCK,
                           "IfMatch": '"lock-etag"'})
        with s3.publish_lock(client, "reports", "archive/" + s3.PARENT_LOCK):
            pass
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("uri", ["s3://reports//", "s3://reports//archive",
                                  "s3://reports/archive//", "s3://reports/archive//dev",
                                  "\ns3://reports/archive", "s3://reports/arch\tive"])
def test_s3_location_does_not_silently_change_the_requested_prefix(uri):
    with pytest.raises(ValueError):
        s3.storage_location(uri)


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

    monkeypatch.setattr(s3, "cleanup", inspect_client)
    assert s3.main(["cleanup", "--s3-uri", "s3://reports/team", "--path", "dev/master",
                    "--before", "2026-01-01T00:00:00Z"]) == 0


def test_group_locks_are_independent_and_invisible_to_root_listing(store, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv("ALLURE_HISTORY_LOCK_TIMEOUT", "0")
    prefix = "archive/"
    first = s3.group_lock_key(prefix, Path("dev/a"))
    second = s3.group_lock_key(prefix, Path("dev/b"))
    listing = s3.directory_listing(store, "reports", prefix, root=True)
    with s3.publish_lock(store, "reports", first):
        with s3.publish_lock(store, "reports", second):
            assert s3.directory_listing(store, "reports", prefix, root=True) == listing
            with pytest.raises(TimeoutError):
                with s3.publish_lock(store, "reports", first):
                    pytest.fail("acquired occupied group lock")
    assert not store.objects


def test_busy_lock_waits_for_release_and_cannot_delete_a_new_owner(store, monkeypatch):
    key = "archive/" + s3.PARENT_LOCK
    store.add(key, b"busy")
    monkeypatch.setenv("ALLURE_HISTORY_LOCK_TIMEOUT", "1")
    monkeypatch.setattr(s3, "sleep", lambda delay: store.objects.pop(key))
    with pytest.raises(ClientError, match="PreconditionFailed"):
        with s3.publish_lock(store, "reports", key):
            store.add(key, b"new owner")
    assert store.objects[key]["body"] == b"new owner"


def test_lock_deadline_stops_retries_without_takeover(store, monkeypatch):
    key = "archive/" + s3.PARENT_LOCK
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
        with s3.publish_lock(store, "reports", key):
            pytest.fail("acquired occupied lock")
    assert delays == [1]
    assert calls == [key]
    assert store.objects[key]["body"] == b"busy"
    assert not store.writes
