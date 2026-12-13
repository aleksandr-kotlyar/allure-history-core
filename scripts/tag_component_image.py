"""Give a published component's exact Core manifest a persistent registry tag."""

import base64
import hashlib
import json
import os
import re
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from scripts.release_version import core_for_adapter

COMPONENT = "https://gitlab.com/api/v4/projects/24847075"
REPO = "aleksandr-kotlyar/allure-history-core"
IMAGE = f"registry.gitlab.com/{REPO}"
MANIFESTS = f"https://registry.gitlab.com/v2/{REPO}/manifests/"
PIN = re.compile(rf"^ +default: {re.escape(IMAGE)}@(sha256:[0-9a-f]{{64}})$", re.MULTILINE)
ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))


def fetch(url, headers=None, data=None):
    request = Request(url, headers=headers or {}, data=data, method="PUT" if data is not None else "GET")
    with urlopen(request, timeout=30) as response:
        return response.read()


def component_digest(version, sha):
    core = core_for_adapter(version)
    if len(f"gitlab-{version}") > 128:
        raise ValueError("Adapter version exceeds registry tag limit")
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("Invalid component commit")
    release = json.loads(fetch(f"{COMPONENT}/releases/{version}"))
    if release["tag_name"] != version or release["commit"]["id"] != sha:
        raise ValueError("Published component does not match the triggering commit")

    pins = set()
    for template in ("allure-history-gitlab", "allure-history-s3", "allure-history-s3-index"):
        url = f"{COMPONENT}/repository/files/templates%2F{template}.yml/raw?ref={sha}"
        pins_in_file = PIN.findall(fetch(url).decode())
        if len(pins_in_file) != 1:
            raise ValueError(f"Expected one GitLab Core digest in {template}")
        pins.add(pins_in_file[0])
    if len(pins) != 1:
        raise ValueError("Component templates pin different Core images")
    digest = pins.pop()
    manifest = fetch(MANIFESTS + core, registry_headers())
    if "sha256:" + hashlib.sha256(manifest).hexdigest() != digest:
        raise ValueError(f"Component {version} does not pin Core {core}")
    print(f"GitLab component {version} uses Core {core}")
    return digest


def registry_headers():
    credentials = f"{os.environ['CI_REGISTRY_USER']}:{os.environ['CI_REGISTRY_PASSWORD']}"
    auth = base64.b64encode(credentials.encode()).decode()
    url = f"https://gitlab.com/jwt/auth?service=container_registry&scope=repository:{REPO}:pull,push"
    token = json.loads(fetch(url, {"Authorization": f"Basic {auth}"}))["token"]
    return {"Authorization": f"Bearer {token}", "Accept": ACCEPT}


def tag_image(tag, digest):
    headers = registry_headers()
    target = MANIFESTS + tag
    try:
        manifest = fetch(target, headers)
    except HTTPError as error:
        if error.code != 404:
            raise
        manifest = fetch(MANIFESTS + digest, headers)
        if "sha256:" + hashlib.sha256(manifest).hexdigest() != digest:
            raise ValueError("Registry returned a different source manifest")
        # Preserve the exact bytes, including every platform in a multi-arch index.
        media_type = json.loads(manifest)["mediaType"]
        fetch(target, {**headers, "Content-Type": media_type}, manifest)
        manifest = fetch(target, headers)
    if "sha256:" + hashlib.sha256(manifest).hexdigest() != digest:
        raise ValueError(f"{tag} points to a different digest")
    print(f"{IMAGE}:{tag} -> {digest}")


if __name__ == "__main__":
    version = os.environ["COMPONENT_VERSION"]
    digest = component_digest(version, os.environ["COMPONENT_COMMIT"])
    tag_image(f"gitlab-{version}", digest)
