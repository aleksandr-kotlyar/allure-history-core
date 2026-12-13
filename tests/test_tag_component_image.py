import hashlib
import json
from urllib.error import HTTPError

import pytest

from scripts import tag_component_image as tags

SHA = "a" * 40
VERSION = "2026.4.3"
TAG = f"gitlab-{VERSION}"
MANIFEST = b'{"mediaType": "application/vnd.oci.image.index.v1+json", "manifests": []}\n'
DIGEST = "sha256:" + hashlib.sha256(MANIFEST).hexdigest()


def test_reads_the_published_commit_and_checks_all_templates(monkeypatch):
    pins = {"allure-history-gitlab": DIGEST, "allure-history-s3": DIGEST, "allure-history-s3-index": DIGEST}

    monkeypatch.setattr(tags, "registry_headers", lambda: {})

    def fetch(url, headers=None):
        if url == tags.MANIFESTS + "2026.4.0":
            return MANIFEST
        if url == f"{tags.COMPONENT}/releases/{VERSION}":
            return json.dumps({"tag_name": VERSION, "commit": {"id": SHA}}).encode()
        assert url.endswith(f"/raw?ref={SHA}")
        template = url.split("%2F")[1].split(".yml")[0]
        return f"      default: {tags.IMAGE}@{pins[template]}\n".encode()

    monkeypatch.setattr(tags, "fetch", fetch)
    assert tags.component_digest(VERSION, SHA) == DIGEST
    with pytest.raises(ValueError, match="commit"):
        tags.component_digest(VERSION, "b" * 40)
    with pytest.raises(ValueError, match="version"):
        tags.component_digest("../latest", SHA)
    pins["allure-history-s3"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="different"):
        tags.component_digest(VERSION, SHA)
    pins.update(dict.fromkeys(pins, "sha256:" + "0" * 64))
    with pytest.raises(ValueError, match="does not pin"):
        tags.component_digest(VERSION, SHA)
    pins["allure-history-s3"] = "latest"
    with pytest.raises(ValueError, match="digest"):
        tags.component_digest(VERSION, SHA)


def test_copies_manifest_once_and_refuses_to_move_a_tag(monkeypatch):
    target = tags.MANIFESTS + TAG
    registry = {tags.MANIFESTS + DIGEST: MANIFEST}
    writes = []

    def fetch(url, headers, data=None):
        if data is not None:
            assert headers["Content-Type"] == "application/vnd.oci.image.index.v1+json"
            writes.append(url)
            registry[url] = data
            return b""
        if url not in registry:
            raise HTTPError(url, 404, "missing", {}, None)
        return registry[url]

    monkeypatch.setattr(tags, "registry_headers", lambda: {})
    monkeypatch.setattr(tags, "fetch", fetch)
    tags.tag_image(TAG, DIGEST)
    assert registry[target] == MANIFEST
    tags.tag_image(TAG, DIGEST)
    registry[target] = b"another image"
    with pytest.raises(ValueError, match="different digest"):
        tags.tag_image(TAG, DIGEST)
    assert writes == [target]
    assert registry[target] == b"another image"


def test_registry_errors_do_not_trigger_writes(monkeypatch):
    def forbidden(url, headers):
        raise HTTPError(url, 403, "forbidden", {}, None)

    monkeypatch.setattr(tags, "registry_headers", lambda: {})
    monkeypatch.setattr(tags, "fetch", forbidden)
    with pytest.raises(HTTPError):
        tags.tag_image(TAG, DIGEST)


@pytest.mark.parametrize("bad_source", [True, False])
def test_checks_manifest_bytes_before_and_after_the_write(monkeypatch, bad_source):
    writes = []

    def fetch(url, headers, data=None):
        if url == tags.MANIFESTS + DIGEST:
            return b"wrong source" if bad_source else MANIFEST
        if data is not None:
            writes.append(data)
            return b""
        if not writes:
            raise HTTPError(url, 404, "missing", {}, None)
        return b"wrong target"

    monkeypatch.setattr(tags, "registry_headers", lambda: {})
    monkeypatch.setattr(tags, "fetch", fetch)
    with pytest.raises(ValueError, match="different"):
        tags.tag_image(TAG, DIGEST)
    assert writes == ([] if bad_source else [MANIFEST])
