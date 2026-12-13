"""Promote only the manifest built and smoke-tested in this tag pipeline."""

import hashlib
import os
from pathlib import Path

from scripts.release_version import check_core, published_versions, release_notes
from scripts.tag_component_image import IMAGE, MANIFESTS, fetch, registry_headers, tag_image


def publish():
    version = os.environ["CI_COMMIT_TAG"]
    check_core(version, os.environ["CI_PIPELINE_CREATED_AT"][:4], published_versions())
    source = "build-" + os.environ["CI_PIPELINE_ID"]
    manifest = fetch(MANIFESTS + source, registry_headers())
    digest = "sha256:" + hashlib.sha256(manifest).hexdigest()
    notes = release_notes(version, Path("CHANGELOG.md").read_text(),
                          f"{IMAGE}@{digest}", os.environ["CI_COMMIT_SHA"])
    tag_image(version, digest)
    Path("core-release.md").write_text(f"Image `{IMAGE}:{version}`\n\n{notes}")


if __name__ == "__main__":
    publish()
