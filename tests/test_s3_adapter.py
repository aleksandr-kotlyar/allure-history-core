from datetime import UTC, datetime
from hashlib import md5
from io import BytesIO
import os

import boto3
from botocore.exceptions import ClientError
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


def test_only_legacy_locks_at_archive_root_are_hidden(store):
    report = "archive/dev/qa-python/qa-mdsp-latest/job_123/"
    attachment = s3.LEGACY_LOCK_DIR + "/groups/attachment"
    store.add(report + attachment, b"report data")
    store.add("archive/" + s3.LEGACY_LOCK_DIR + "/groups/other", b"publisher")
    store.add("archive/" + s3.LEGACY_LOCK_DIR + "/parents", b"registration")
    _, folders = s3.directory_listing(store, "reports", "archive/", root=True)
    assert folders == {"dev"}
    assert attachment in s3.inventory(store, "reports", report)


@pytest.mark.parametrize("key", ["archive/../../escape/index.html", "archive/a\\b/index.html"])
def test_inventory_rejects_unsafe_s3_paths(store, key):
    store.add(key, b"bad key")
    with pytest.raises(ValueError, match="Unsafe relative"):
        s3.inventory(store, "reports", "archive/")
    assert store.writes == []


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
