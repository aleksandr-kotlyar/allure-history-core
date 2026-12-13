from pathlib import Path

import pytest

from scripts import publish_core
from scripts.release_version import check_core, core_for_adapter, next_core


def test_core_series_increment_numerically_and_reset_in_january():
    assert next_core("2026", ["2026.4.1", "2026.2.11"]) == "2026.13.0"
    assert next_core("2026", ["2026.4.1", "2026.13.0", "2026.14.0-rc"]) == "2026.14.0"
    assert next_core("2027", ["2027.9.0", "2027.10.0"]) == "2027.11.0"
    assert next_core("2027", ["2026.13.0"]) == "2027.1.0"
    check_core("2026.13.0", "2026", ["2026.4.1", "2026.13.0"])


@pytest.mark.parametrize("tag", [
    "2026.4.0", "2026.5.0", "2026.12.0", "2025.13.0", "2026.13.1", "2026.013.0", "2026.14.0", "latest",
])
def test_core_rejects_reuse_skips_and_adapter_tags(tag):
    with pytest.raises(ValueError):
        check_core(tag, "2026", ["2026.4.1"])


def test_adapters_share_a_series_and_count_independently():
    assert core_for_adapter("2026.13.1") == core_for_adapter("2026.13.17") == "2026.13.0"
    for tag in ["2026.13.0", "2026.13.01", "2026.5", "2026.0.1"]:
        with pytest.raises(ValueError):
            core_for_adapter(tag)


def test_release_only_promotes_the_current_pipelines_manifest(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name, value in {"CI_PIPELINE_ID": "42", "CI_PIPELINE_CREATED_AT": "2026-03-01",
                        "CI_COMMIT_TAG": "2026.13.0", "CI_COMMIT_SHA": "a" * 40}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(publish_core, "published_versions", lambda: ["2026.4.1"])
    monkeypatch.setattr(publish_core, "registry_headers", lambda: {})

    def fetch(url, headers):
        assert url == publish_core.MANIFESTS + "build-42"
        return b"manifest"

    monkeypatch.setattr(publish_core, "fetch", fetch)
    writes = []
    monkeypatch.setattr(publish_core, "tag_image", lambda *args: writes.append(args))
    Path("CHANGELOG.md").write_text("## Unreleased\nOther change\n")
    with pytest.raises(ValueError, match="changelog"):
        publish_core.publish()
    assert not writes
    Path("CHANGELOG.md").write_text("## 2026.13.0 (2026-03-01)\n### Added\nS3\n## 2026.4.1\nOld\n")
    publish_core.publish()
    (version, digest), = writes
    notes = Path("core-release.md").read_text()
    assert version == "2026.13.0" and f"{publish_core.IMAGE}@{digest}" in notes
    assert "S3" in notes and "Old" not in notes and "a" * 40 in notes
