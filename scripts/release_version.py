"""Version checks for Core tags and the adapters that consume them."""

import os
import re
import json
from urllib.request import urlopen
from pathlib import Path

VERSION = re.compile(r"([1-9][0-9]{3})\.([1-9][0-9]*)\.(0|[1-9][0-9]*)")


def core_for_adapter(version):
    match = VERSION.fullmatch(version)
    if not match or match[3] == "0":
        raise ValueError("Expected adapter version YYYY.CORE.N with N starting at 1")
    return f"{match[1]}.{match[2]}.0"


def next_core(year, tags):
    # Count the 12 distinct 2026 versions across the monorepo and Core before the switch.
    legacy_count = 12 if year == "2026" else 0
    series = [int(m[2]) for tag in tags if (m := VERSION.fullmatch(tag)) and m[1] == year]
    return f"{year}.{max([legacy_count, *series]) + 1}.0"


def check_core(version, year, tags):
    expected = next_core(year, [tag for tag in tags if tag != version])
    if version != expected:
        raise ValueError(f"Expected Core {expected} (YYYY.CORE.0), got {version}")


def release_notes(version, changelog, image, sha):
    entries = re.split(r"^## ", changelog, flags=re.MULTILINE)
    sections = [entry.partition("\n")[2].strip() for entry in entries
                if entry.split(maxsplit=1)[:1] == [version]]
    if len(sections) != 1 or not sections[0]:
        raise ValueError(f"Expected one changelog section for {version}")
    body = sections[0]
    return f"{body}\n\nCore image `{image}`\n\nSource commit `{sha}`\n"


def published_versions():
    url = "https://gitlab.com/api/v4/projects/83324453/releases"
    page = 1
    while page:
        with urlopen(f"{url}?per_page=100&page={page}", timeout=30) as response:
            for item in json.load(response):
                if not item.get("upcoming_release"):
                    yield item["tag_name"]
            page = response.headers.get("X-Next-Page")


if __name__ == "__main__":
    year = os.environ["CI_PIPELINE_CREATED_AT"][:4]
    tag = os.environ.get("CI_COMMIT_TAG")
    if tag:
        check_core(tag, year, published_versions())
        release_notes(tag, Path("CHANGELOG.md").read_text(), "pending", os.environ["CI_COMMIT_SHA"])
        print(f"Core {tag} | first adapter version {tag[:-1]}1")
    else:
        print(f"Next Core version {next_core(year, published_versions())} | YYYY.CORE.0")
