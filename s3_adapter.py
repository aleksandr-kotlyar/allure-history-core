"""Publish Allure report history and manage navigation in S3-compatible storage."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
import re
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError

from allure_history import http_base_url
from report_paths import report_group_path
from ci_adapter import env_or, output_file_path, report_group, report_name as job_report_name
import generate_index as gui
import s3_cleanup as retention
from s3_transfer import HTML_HEADERS, ReportTransfers
from s3_tree import (GROUP_LOCKS, LOCK_DIR, LOCK_NAME, IndexChanged, MAX_NAVIGATION_BYTES, MAX_TIMESTAMP_BYTES, SparseTree,
                     directory_listing, head_if_present, inventory, listing_version, relative_key)

PARENT_LOCK = LOCK_DIR + "/parents"
BACKUP_HEADERS = ("ContentType", "CacheControl", "ContentEncoding", "ContentDisposition",
                  "ContentLanguage", "Metadata", "WebsiteRedirectLocation")


def navigation_headers(key: str) -> dict:
    if PurePosixPath(key).name == gui.NAVIGATION_METADATA_FILENAME:
        return {"ContentType": "application/json", "CacheControl": "no-cache"}
    return HTML_HEADERS


def legacy_navigation(client, bucket, key, item):
    """Only retire sidecars matching Core's published headers and schema."""
    if item["Size"] > MAX_NAVIGATION_BYTES:
        return None
    data, response = read_object(client, bucket, key)
    if response["ETag"] != item["ETag"]:
        raise RuntimeError(f"Navigation changed during migration: {key}")
    headers = {name: response[name] for name in BACKUP_HEADERS if response.get(name)}
    if headers != navigation_headers(key):
        return None
    try:
        record = json.loads(data)
    except ValueError:
        return None
    if (not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 1
            or not isinstance(record.get("modified_at"), str) or "latest" not in record):
        return None
    extras = record.keys() - {"version", "modified_at", "latest"}
    if extras:
        if (extras - {"reports", "index_sha256"}
                or not re.fullmatch("[0-9a-f]{64}", str(record.get("index_sha256")))):
            return None
        rows = record.get("reports", {})
        if not isinstance(rows, dict) or not all(
                isinstance(row, dict) and row.keys() == {"modified_at", "statistic", "duration"}
                and isinstance(row["modified_at"], str) for row in rows.values()):
            return None
    latest = record["latest"]
    if latest is not None and (not isinstance(latest, dict) or latest.keys() != {"path", "modified_at"}
                               or not all(isinstance(value, str) for value in latest.values())):
        return None
    return data, response


def verify_index(client, bucket, key, page):
    data, _ = read_object(client, bucket, key)
    if data != page.read_bytes() or gui.NAVIGATION_TAG.encode() not in data:
        raise RuntimeError(f"Cannot verify updated navigation: {key}")


def storage_location(uri: str) -> tuple[str, str]:
    if any(ord(char) < 32 for char in uri):
        raise ValueError("--s3-uri must not contain control characters")
    parsed = urlsplit(uri)
    if (parsed.scheme != "s3" or not parsed.netloc or parsed.username
            or ":" in parsed.netloc or parsed.query or parsed.fragment):
        raise ValueError("--s3-uri must be s3://bucket[/prefix]")
    prefix = parsed.path.removeprefix("/").removesuffix("/")
    if prefix:
        relative_key(prefix)
    elif parsed.path not in {"", "/"}:
        raise ValueError("--s3-uri must not contain empty path segments")
    return parsed.netloc, prefix + "/" if prefix else ""


def validate_navigation_root(prefix: str, objects: dict) -> None:
    scope_name = Path(prefix.rstrip("/")).name
    if "index.html" in objects and (
            gui.job_id(Path(scope_name)) is not None
            or gui.report_datetime(Path(scope_name)) is not None
            or any(key.startswith(("widgets/", "data/")) for key in objects)):
        raise ValueError("--s3-uri must select a navigation root, not an Allure report")


def fingerprint(objects: dict) -> str:
    values = sorted((key, item["ETag"]) for key, item in objects.items())
    return sha256(json.dumps(values).encode()).hexdigest()


def read_object(client, bucket: str, key: str) -> tuple[bytes, dict]:
    response = client.get_object(Bucket=bucket, Key=key)
    try:
        return response["Body"].read(), response
    finally:
        response["Body"].close()


def materialize(client, bucket: str, prefix: str, objects: dict, source: Path) -> list[str]:
    """Fetch metadata only; report index bodies and attachments stay in S3."""
    markers = set()
    namespaces = set()
    for key in objects:
        parts = PurePosixPath(key).parts
        if parts[-1] == gui.INDEX_FILENAME and len(parts) > 1 and parts[-2] not in gui.HIDDEN_INDEX_ENTRIES:
            namespaces.add(PurePosixPath(*parts[:-2]))
        for position, part in enumerate(parts[:-1]):
            if part in {"widgets", "data"}:
                markers.add(PurePosixPath(*parts[:position]).as_posix())
    reports = []
    report_paths = set()
    for key in sorted(objects, key=lambda value: (value.count("/"), value)):
        path = PurePosixPath(key)
        parent = path.parent
        if path.name != gui.INDEX_FILENAME or parent == PurePosixPath("."):
            continue
        if any(part in {"history", ".history", "latest"} for part in parent.parts):
            continue
        if any(ancestor.as_posix() in report_paths for ancestor in parent.parents):
            continue
        if parent.as_posix() in markers or (gui.report_name(parent) and parent not in namespaces):
            reports.append(parent.as_posix())
            report_paths.add(parent.as_posix())
            local = source / parent
            local.mkdir(parents=True, exist_ok=True)
            (local / gui.INDEX_FILENAME).touch()
            (local / "widgets").mkdir(exist_ok=True)
            for suffix, limit in ((gui.SUMMARY_FILENAME, 2_000_000),
                                  (gui.MODIFIED_AT_FILENAME, 64_000)):
                metadata_key = (parent / suffix).as_posix()
                item = objects.get(metadata_key)
                if item is None or item.get("Size", 0) > limit:
                    continue
                data, response = read_object(client, bucket, prefix + metadata_key)
                if response["ETag"] != item["ETag"]:
                    raise RuntimeError("Report metadata changed while preparing; create a new plan")
                destination = source / metadata_key
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
    # Keep empty neighbouring navigation groups, without traversing report internals.
    histories, pending = set(), set()
    for key in objects:
        path = PurePosixPath(key)
        partial = next((p for p in path.parents if (p.name.startswith("job_") or gui.report_datetime(p))
                        and (p / gui.INDEX_FILENAME).as_posix() not in objects), None)
        if partial is not None:
            pending.add(partial.parent)
            continue
        if any(parent.as_posix() in report_paths for parent in path.parents):
            continue
        if path.name == gui.INDEX_FILENAME and gui.LATEST_DIRNAME not in path.parts:
            (source / path.parent).mkdir(parents=True, exist_ok=True)
        for position, part in enumerate(path.parts[:-1]):
            if part in {".history", "history"}:
                group = PurePosixPath(*path.parts[:position])
                if part == ".history":
                    (source / group).mkdir(parents=True, exist_ok=True)
                else:
                    histories.add(group)
                break
    # Current trends may already be staged for an unfinished first report.
    for group in histories - pending:
        (source / group).mkdir(parents=True, exist_ok=True)
    source.mkdir(parents=True, exist_ok=True)
    return reports


def save_plan(path: Path, plan: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def index_scope(target, recursive):
    if target is None and recursive is None:
        return "", True  # Existing unscoped CLI.
    if not target or target.strip() != target or any(c in target for c in "*?[]"):
        raise ValueError("Provide a non-empty index path or / for the root")
    if recursive not in (None, "true", "false"):
        raise ValueError("Index recursion must be true or false")
    scope = "" if target == "/" else report_group_path(target, "", "").as_posix() + "/"
    if scope.startswith(LOCK_DIR + "/"):
        raise ValueError("The S3 lock directory is reserved")
    return scope, recursive == "true"


def scan_index(client, bucket, prefix, scope, recursive):
    """Scope both discovery and the subsequent conditional apply/rollback."""
    base = prefix + scope
    if recursive:
        items = inventory(client, bucket, base, root=not scope)
        validate_navigation_root(base, items)
        return {scope + k: v for k, v in items.items()}
    files, folders = directory_listing(client, bucket, base, root=not scope)
    if folders & {"widgets", "data"}:
        raise ValueError("The index path must not be a report")
    items = {scope + k: v for k, v in files.items()}
    for name in folders:
        path = scope + name + "/"
        # Include the directory name in the fingerprint without entering a sibling.
        items[path] = {"ETag": ""}
        if name == "latest":
            page = head_if_present(client, bucket, prefix + path + "index.html")
            if page:
                items[path + "index.html"] = page
        elif name.startswith("job_") or gui.report_datetime(Path(name)):
            for leaf in ("index.html", gui.MODIFIED_AT_FILENAME, gui.SUMMARY_FILENAME):
                item = head_if_present(client, bucket, prefix + path + leaf)
                if item:
                    items[path + leaf] = item
    return items


def render_navigation(args, client, bucket, prefix, output, scope, recursive, objects):
    source = output / "source"
    target = source / scope
    relative = {k[len(scope):]: v for k, v in objects.items() if not k.endswith("/")}
    reports = materialize(client, bucket, prefix + scope, relative, target)
    if not recursive:
        for key in objects:
            child = key[len(scope):].rstrip("/")
            if (key.endswith("/") and child not in gui.HIDDEN_INDEX_ENTRIES
                    and not child.startswith("job_") and not gui.report_datetime(Path(child))):
                (target / child).mkdir(exist_ok=True)
    folders = gui.iter_index_folders(target) if recursive else [target]
    previous_pages = {}
    missing_dates = {}
    for name in reports:
        report = target / name
        if not (report / gui.MODIFIED_AT_FILENAME).exists():
            missing_dates.setdefault(report.parent, []).append(report)
    for folder in reversed(folders):
        key = (folder.relative_to(source) / gui.INDEX_FILENAME).as_posix()
        if key in objects:
            data, meta = read_object(client, bucket, prefix + key)
            if meta["ETag"] != objects[key]["ETag"]:
                raise RuntimeError("Index changed during refresh")
            previous_pages[key] = data, meta
            (folder / gui.INDEX_FILENAME).write_bytes(data)
        # The previous navigation page is also the rollback copy. Consult its
        # row before falling back to the snapshot entry point's upload time.
        for report in missing_dates.get(folder, ()):
            if not gui.read_modified_at(report):
                entry = (report.relative_to(source) / gui.INDEX_FILENAME).as_posix()
                (report / gui.MODIFIED_AT_FILENAME).write_text(objects[entry]["LastModified"].isoformat())
        chosen = ""
        if getattr(args, "path", None) is not None:
            if folder == target:
                chosen = os.environ.get("ALLURE_DEFAULT_NS", "")
            else:
                chosen = gui.saved_navigation(folder).get("default_namespace") or "master"
        links = None
        if not recursive:
            record = gui.saved_navigation(folder)
            known = record.get("links", {})
            children = {p.name for p in folder.iterdir() if p.is_dir() and p.name not in gui.HIDDEN_INDEX_ENTRIES}
            if children.intersection(record.get("reports", {})) - set(reports):
                raise ValueError("Custom report names require --recursive true")
            # A point refresh cannot tell which unindexed prefixes have an alias.
            links = {name: known[name] for name in children if isinstance(known, dict)
                     and known.get(name) in ("project", "namespace")}
        gui.index_folder(folder, root=source, output_dir=output / "public", links=links,
                         report_base_url=args.public_url.rstrip("/"), default_ns=chosen)
        alias = (folder.relative_to(source) / "latest/index.html").as_posix()
        destination = output / "public" / alias
        if alias in objects and not destination.exists():
            body, meta = read_object(client, bucket, prefix + alias)
            if meta["ETag"] != objects[alias]["ETag"]:
                raise RuntimeError("Alias changed during refresh")
            if gui.managed_alias(body):
                previous_pages[alias] = body, meta
                destination.parent.mkdir(exist_ok=True)
                destination.write_bytes(gui.EMPTY_LATEST)
    return [scope + name for name in reports], previous_pages


def prepare(args, client) -> Path:
    bucket, prefix = storage_location(args.s3_uri)
    http_base_url(args.public_url)
    output = Path(args.output_dir).resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("--output-dir must be empty; use a new directory for each plan")
    output.mkdir(parents=True, exist_ok=True)
    scope, recursive = index_scope(getattr(args, "path", None), getattr(args, "recursive", None))
    objects = scan_index(client, bucket, prefix, scope, recursive)
    if scope and not objects:
        raise ValueError(f"No data at index path {scope}")
    previous_title = gui.PUBLIC_TITLE
    intro = os.environ.get(gui.SHOW_INTRO_ENV)
    try:
        if intro is None:
            os.environ[gui.SHOW_INTRO_ENV] = "false"
        gui.PUBLIC_TITLE = args.public_title
        reports, previous_pages = render_navigation(args, client, bucket, prefix, output, scope, recursive, objects)
    finally:
        gui.PUBLIC_TITLE = previous_title
        if intro is None:
            os.environ.pop(gui.SHOW_INTRO_ENV, None)

    navigation = sorted(path.relative_to(output / "public").as_posix()
                        for path in (output / "public").rglob("*") if path.is_file())

    def backup(key, body, response):
        destination = output / "backup" / key
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(body)
        headers = {name: response[name] for name in BACKUP_HEADERS if name in response}
        return {"etag": response["ETag"], "sha256": sha256(body).hexdigest(), "headers": headers}

    operations, deletions = [], []
    for key in navigation:
        data = (output / "public" / key).read_bytes()
        previous = None
        if key in objects:
            body, response = previous_pages.get(key) or read_object(client, bucket, prefix + key)
            if response["ETag"] != objects[key]["ETag"]:
                raise RuntimeError("Navigation changed while preparing; create a new plan")
            if body == data and all(response.get(k) == v for k, v in navigation_headers(key).items()):
                continue
            previous = backup(key, body, response)
        operations.append({"key": key, "action": "replace" if previous else "create",
                           "sha256": sha256(data).hexdigest(), "previous": previous})
        folder = PurePosixPath(key).parent
        legacy = str(folder / gui.NAVIGATION_METADATA_FILENAME)
        if folder.name != gui.LATEST_DIRNAME and legacy in objects:
            old = legacy_navigation(client, bucket, prefix + legacy, objects[legacy])
            if old:
                deletions.append({"key": legacy, "action": "delete", "sha256": None,
                                  "previous": backup(legacy, *old)})
    # Older publishers must reject plans with deletions before writing any HTML.
    plan = {"version": 4 if deletions else 2, "s3_uri": args.s3_uri, "public_url": args.public_url,
            "reports": reports, "navigation": navigation,
            "source_fingerprint": fingerprint(objects), "state": "prepared",
            "operations": operations + deletions}
    if getattr(args, "path", None) is not None:
        plan.update(path=args.path, recursive="true" if recursive else "false")
        if not recursive and not reports:
            plan["children"] = sorted(name.rstrip("/") for name in objects
                                      if name.endswith("/") and Path(name).name not in gui.HIDDEN_INDEX_ENTRIES)
    path = output / "plan.json"
    save_plan(path, plan)
    print(f"Prepared {len(plan['operations'])} navigation change(s): {path}")
    return path


def progress_path(path: Path, plan: dict) -> Path:
    identifier = plan["progress_id"]
    if (not isinstance(identifier, str) or len(identifier) != 32
            or any(char not in "0123456789abcdef" for char in identifier)):
        raise ValueError("Invalid progress identifier")
    return path.with_suffix(f".{identifier}.jsonl")


def replay_progress(path: Path, plan: dict) -> None:
    operations = plan["operations"]
    with progress_path(path, plan).open("rb") as stream:
        for line in stream:
            # An interrupted append cannot have triggered the next S3 request.
            if not line.endswith(b"\n"):
                break
            index, field, value = json.loads(line)
            if (type(index) is not int or not 0 <= index < len(operations)
                    or not ((field in ("attempted", "rolled_back") and value is True)
                            or (field == "published_etag" and isinstance(value, str) and value))):
                raise ValueError("Invalid navigation progress record")
            operations[index][field] = value


@contextmanager
def track_progress(path: Path, plan: dict):
    previous = progress_path(path, plan) if plan["version"] in (3, 5) else None
    # Older readers must reject an incomplete checkpoint instead of skipping its journal.
    plan["version"] = 5 if plan["version"] >= 4 else 3
    plan["progress_id"] = uuid4().hex
    journal = progress_path(path, plan)
    with journal.open("xb") as stream:
        save_plan(path, plan)
        if previous is not None:
            previous.unlink()

        def record(index: int, field: str, value):
            stream.write((json.dumps([index, field, value]) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
            plan["operations"][index][field] = value

        yield record

    plan["version"] = 4 if plan["version"] == 5 else 2
    del plan["progress_id"]
    save_plan(path, plan)
    journal.unlink()


def load_plan(path: Path) -> dict:
    plan = json.loads(path.read_text(encoding="utf-8"))
    if plan.get("version") not in (1, 2, 3, 4, 5):
        raise ValueError("Unsupported plan version")
    storage_location(plan["s3_uri"])
    scope, recursive = index_scope(plan.get("path"), plan.get("recursive"))
    reports = set(plan["reports"])
    pages = set()
    for entry in plan["operations"]:
        key = relative_key(entry["key"])
        parts = PurePosixPath(key).parts
        if not key.startswith(scope) or (not recursive and key[len(scope):] not in
                {gui.INDEX_FILENAME, "latest/index.html", gui.NAVIGATION_METADATA_FILENAME}):
            raise ValueError(f"Outside the requested index path: {key}")
        if (parts[-1] not in {"index.html", gui.NAVIGATION_METADATA_FILENAME}
                or any(p in {"history", ".history"} for p in parts)
                or any(parent.as_posix() in reports for parent in PurePosixPath(key).parents)):
            raise ValueError(f"Plan would modify a report or history: {key}")
        if entry["action"] == "delete":
            if (plan["version"] < 4 or parts[-1] != gui.NAVIGATION_METADATA_FILENAME
                    or not entry.get("previous") or PurePosixPath(key).parent not in pages):
                raise ValueError(f"Invalid legacy navigation deletion: {key}")
        elif parts[-1] == gui.INDEX_FILENAME and PurePosixPath(key).parent.name != gui.LATEST_DIRNAME:
            pages.add(PurePosixPath(key).parent)
        for directory, expected in (("public", entry["sha256"]),
                                    ("backup", (entry.get("previous") or {}).get("sha256"))):
            if expected is not None:
                file = (path.parent / directory / key).resolve()
                if not file.is_relative_to(path.parent.resolve()) or sha256(file.read_bytes()).hexdigest() != expected:
                    raise ValueError(f"Plan file changed: {directory}/{key}")
    if plan["version"] in (3, 5):
        if plan["state"] not in ("publishing", "rolling-back") or "progress_id" not in plan:
            raise ValueError("Missing or invalid progress checkpoint")
        replay_progress(path, plan)
    return plan


def rollback_targets(plan: dict, client, bucket: str, prefix: str, objects: dict) -> dict:
    targets = {}
    for entry in plan["operations"]:
        if not entry.get("attempted") or entry.get("rolled_back"):
            continue
        key = entry["key"]
        previous = entry["previous"]
        current = objects.get(key)
        if current is None:
            if entry["action"] == "delete":
                targets[key] = "*"
                continue
            if previous is None:
                targets[key] = None
                continue
            raise RuntimeError(f"Refusing to restore an externally deleted object: {key}")
        body, response = read_object(client, bucket, prefix + key)
        digest = sha256(body).hexdigest()
        if previous and digest == previous["sha256"] and all(
                response.get(name) == previous["headers"].get(name) for name in BACKUP_HEADERS):
            targets[key] = None
        elif (digest == entry["sha256"]
              and (not entry.get("published_etag") or response["ETag"] == entry["published_etag"])
              and all(response.get(name) == navigation_headers(key).get(name)
                      for name in BACKUP_HEADERS if name != "Metadata")
              and not response.get("Metadata")):
            targets[key] = response["ETag"]
        else:
            raise RuntimeError(f"Refusing to roll back changed object: {key}")
    return targets


def lock_attempts(bucket: str, key: str):
    value = env_or("ALLURE_HISTORY_S3_LOCK_TIMEOUT", env_or("ALLURE_HISTORY_LOCK_TIMEOUT", "300"))
    if not value.isdecimal():
        raise ValueError("ALLURE_HISTORY_S3_LOCK_TIMEOUT must be a non-negative integer in seconds")
    timeout = int(value)
    deadline = monotonic() + timeout
    waiting = False
    while not waiting or monotonic() < deadline:
        yield
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        if not waiting:
            print(f"Waiting up to {timeout}s for lock s3://{bucket}/{key}", file=sys.stderr, flush=True)
            waiting = True
        sleep(min(1, remaining))
    raise TimeoutError(f"Timed out after {timeout}s waiting for lock s3://{bucket}/{key}")


def group_lock_key(prefix, group):
    return prefix + GROUP_LOCKS + group.as_posix()


@contextmanager
def publish_lock(client, bucket: str, prefix: str, *, name=LOCK_NAME, group=None, check_gate=True):
    key = group_lock_key(prefix, group) if group is not None else prefix + name
    owner = uuid4().hex.encode()
    for _ in lock_attempts(bucket, key):
        try:
            response = client.put_object(Bucket=bucket, Key=key, Body=owner, IfNoneMatch="*")
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status != 412 and code not in {"PreconditionFailed", "ConditionalRequestConflict"}:
                raise
            continue
        try:
            # Announce the group before checking the maintenance lock. A
            # concurrent refresh either sees this marker or holds the gate.
            if group is not None and check_gate and head_if_present(client, bucket, prefix + LOCK_NAME):
                continue
            yield
            return
        finally:
            client.delete_object(Bucket=bucket, Key=key, IfMatch=response["ETag"])


@contextmanager
def navigation_lock(client, bucket, prefix):
    with publish_lock(client, bucket, prefix):
        groups = prefix + GROUP_LOCKS
        for _ in lock_attempts(bucket, groups):
            pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=groups)
            if not any(page.get("Contents") for page in pages):
                with publish_lock(client, bucket, prefix, name=PARENT_LOCK):
                    yield
                return


def apply_plan(path: Path, client, *, rollback: bool = False) -> None:
    plan = load_plan(path)
    bucket, prefix = storage_location(plan["s3_uri"])
    if not rollback and plan["version"] == 1:
        raise ValueError("Version 1 plans cannot verify unchanged indexes; create a new plan")
    if not rollback and plan["state"] != "prepared":
        raise ValueError("Plan was already attempted; roll it back or create a new plan")
    scope, recursive = index_scope(plan.get("path"), plan.get("recursive"))
    with ExitStack() as locks:
        if recursive and not scope:
            locks.enter_context(navigation_lock(client, bucket, prefix))
        else:
            # Once the first group is held, maintenance waits for us. Waiting
            # for its gate again while taking the remaining groups would deadlock.
            groups = sorted({Path(report).parent for report in plan["reports"]})
            for i, group in enumerate(groups):
                locks.enter_context(publish_lock(client, bucket, prefix, group=group, check_gate=i == 0))
            locks.enter_context(publish_lock(client, bucket, prefix, name=PARENT_LOCK))
        if not rollback:
            # Check first uploads before the final LIST. A failed publisher
            # removes its staged prefix before releasing the group lock.
            for name in plan.get("children", []):
                if head_if_present(client, bucket, group_lock_key(prefix, Path(name))):
                    raise RuntimeError(f"Publication in progress at {name}. Retry refresh-gui")
        objects = scan_index(client, bucket, prefix, scope, recursive)
        if not rollback:
            if fingerprint(objects) != plan["source_fingerprint"]:
                raise RuntimeError("Source tree changed; create a new plan")
            for entry in plan["operations"]:
                expected = (entry["previous"] or {}).get("etag")
                if objects.get(entry["key"], {}).get("ETag") != expected:
                    raise RuntimeError("Navigation changed; create a new plan")
        targets = rollback_targets(plan, client, bucket, prefix, objects) if rollback else {}
        plan["state"] = "rolling-back" if rollback else "publishing"
        with track_progress(path, plan) as record:
            indices = range(len(plan["operations"]))
            for index in reversed(indices) if rollback else indices:
                entry = plan["operations"][index]
                key = entry["key"]
                if rollback:
                    if key not in targets:
                        continue
                    if targets[key] is None:
                        record(index, "rolled_back", True)
                        continue
                    if entry["previous"]:
                        condition = {"IfNoneMatch": "*"} if targets[key] == "*" else {"IfMatch": targets[key]}
                        client.put_object(Bucket=bucket, Key=prefix + key,
                                          Body=(path.parent / "backup" / key).read_bytes(),
                                          **condition, **entry["previous"]["headers"])
                    else:
                        client.delete_object(Bucket=bucket, Key=prefix + key, IfMatch=targets[key])
                    record(index, "rolled_back", True)
                elif entry["action"] == "delete":
                    page = str(PurePosixPath(key).with_name(gui.INDEX_FILENAME))
                    if not legacy_navigation(client, bucket, prefix + key, objects[key]):
                        raise RuntimeError(f"Legacy navigation changed: {key}")
                    verify_index(client, bucket, prefix + page, path.parent / "public" / page)
                    record(index, "attempted", True)
                    client.delete_object(Bucket=bucket, Key=prefix + key, IfMatch=entry["previous"]["etag"])
                else:
                    record(index, "attempted", True)
                    condition = {"IfMatch": entry["previous"]["etag"]} if entry["previous"] else {"IfNoneMatch": "*"}
                    response = client.put_object(Bucket=bucket, Key=prefix + key,
                                                 Body=(path.parent / "public" / key).read_bytes(),
                                                 **navigation_headers(key), **condition)
                    record(index, "published_etag", response["ETag"])
            plan["state"] = "rolled-back" if rollback else "published"
    print(f"Navigation {plan['state']}: {path}")


def transfer_files(operation, files) -> None:
    with ThreadPoolExecutor(max_workers=8) as executor:
        for _ in executor.map(operation, files):
            pass


@contextmanager
def protect_files(client, bucket, prefix, previous, files, transfers, backup, *, navigation=None):
    """Restore the replaced files if a transfer fails, including lost responses."""
    headers = {}

    def save(key):
        if previous is None:
            folder = Path(key).parent
            cached = navigation.listings.get(folder, ({},))[0].get(gui.INDEX_FILENAME)
            meta = navigation.page_headers.get((prefix + key, cached["ETag"])) if cached else None
            if meta is None:
                meta = head_if_present(client, bucket, prefix + key)
            if meta is None:
                return
        else:
            meta = client.head_object(Bucket=bucket, Key=prefix + key, IfMatch=previous[key]["ETag"])
        headers[key] = {k: meta[k] for k in BACKUP_HEADERS if k in meta}
        path = backup / key
        if navigation is not None and not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            # A refresh can replace the JSON after preflight. Reuse only the exact version.
            data = navigation.navigation_bytes.get((prefix + key, meta["ETag"])) if navigation else None
            if data is None:
                client.download_file(bucket, prefix + key, str(path), Config=transfers.config)
            else:
                path.write_bytes(data)

    transfer_files(save, files if previous is None else files & previous.keys())
    if previous is not None:
        transfers.copy_files(backup, prefix, [k for k in headers if not (backup / k).is_file()], upload=False)
        # Reuse the rollback copy before any writes. Unfinished first uploads
        # have no entry page and can still be completed by the same job ID.
        if gui.INDEX_FILENAME in previous and previous.keys() - files:
            marker = backup / gui.MODIFIED_AT_FILENAME
            if not marker.is_file() or not retention.verify_file_set(previous, prefix, marker.read_text(encoding="utf-8")):
                raise ValueError(f"Cannot prune {prefix} without files_sha256. Inspect the previous snapshot")
    try:
        yield
    except Exception:
        # All in-flight transfers have stopped. Include writes whose response was lost.
        def restore(key):
            if navigation is not None:
                # A failed conditional write or a later edit belongs to someone else.
                if head_if_present(client, bucket, prefix + key) is None:
                    return
                body, current = read_object(client, bucket, prefix + key)
                if body != (navigation.public / key).read_bytes():
                    return
                if key in headers:
                    client.put_object(Bucket=bucket, Key=prefix + key, IfMatch=current["ETag"],
                                      Body=(backup / key).read_bytes(), **headers[key])
                else:
                    client.delete_object(Bucket=bucket, Key=prefix + key, IfMatch=current["ETag"])
            elif key in headers:
                client.upload_file(str(backup / key), bucket, prefix + key,
                                   ExtraArgs=headers[key], Config=transfers.config)
            elif current := head_if_present(client, bucket, prefix + key):
                client.delete_object(Bucket=bucket, Key=prefix + key, IfMatch=current["ETag"])

        transfer_files(restore, files - {"index.html"})
        if "index.html" in files:
            restore("index.html")
        raise


def create_missing_pages(tree, missing):
    """Create destinations before links, without claiming another writer's pages."""
    if not missing:
        return
    owner = {"allure-publication": uuid4().hex}
    created = {}
    for path in reversed(missing):
        folder = path.parent.relative_to(tree.public)
        key = tree.key(folder, gui.INDEX_FILENAME)
        try:
            page = tree.client.put_object(Bucket=tree.bucket, Key=key, Body=path.read_bytes(),
                                          Metadata=owner, IfNoneMatch="*", **HTML_HEADERS)
        except Exception:
            # Distinguish a lost response from a conflict or an absent parent.
            page = head_if_present(tree.client, tree.bucket, key)
            if page is None:
                # A child left behind would look registered on its own retry.
                for child, etag in reversed(created.items()):
                    if child.is_relative_to(folder):
                        tree.client.delete_object(Bucket=tree.bucket, Key=tree.key(child, gui.INDEX_FILENAME),
                                                  IfMatch=etag)
                raise
            if page.get("Metadata") != owner:
                raise
        created[folder] = page["ETag"]


def publish_job(args, client=None, credentials=None) -> None:
    if args.provider == "github":
        import github_adapter as provider
    else:
        import gitlab_adapter as provider
        provider.prepare_publication()

    if client is None:
        import boto3
        session = boto3.Session()
        client = session.client("s3")
        credentials = session.get_credentials()
    bucket, prefix = storage_location(args.s3_uri)
    if not prefix:
        raise ValueError("Report publication requires a dedicated, non-root S3 prefix")
    public_url = http_base_url(args.public_url)
    provider.validate_runtime_commands()
    provider.ensure_results_present()
    public = Path(args.public_dir).resolve()
    if public.exists() and any(public.iterdir()):
        raise ValueError("--public-dir must be empty; use a clean report workspace")
    public.mkdir(parents=True, exist_ok=True)
    transfers = ReportTransfers(client, bucket, credentials)
    group = report_group(provider.report_branch())
    if group.parts[0] == LOCK_DIR:
        raise ValueError("The S3 lock directory is reserved")
    report_name = job_report_name(provider.job_id())

    def restore_history(scope, objects):
        source = scope
        files = [key for key in objects if key and not key.endswith("/")]
        if not files:
            source = (group / ".history").as_posix()
            files = list(inventory(client, bucket, prefix + source + "/"))

        transfers.copy_files(public / scope, prefix + source + "/", files, upload=False)
        # Allure replaces history during generation. Keep the original bytes
        # for rollback, never treating a legacy import as an existing object.
        if source == scope:
            shutil.copytree(public / scope, backup / "history")

    def upload(path):
        transfers.upload(path, prefix + path.relative_to(public).as_posix())

    def publish_navigation(tree):
        previous_intro = os.environ.get(gui.SHOW_INTRO_ENV)
        previous_title = gui.PUBLIC_TITLE
        try:
            os.environ.setdefault(gui.SHOW_INTRO_ENV, "false")
            gui.PUBLIC_TITLE = args.public_title
            for folder in sorted(tree.force, key=lambda value: len(value.parts), reverse=True):
                gui.index_folder(public / folder, root=public, default_ns=tree.defaults.get(folder, ""))
            missing = tree.missing_navigation()
        finally:
            gui.PUBLIC_TITLE = previous_title
            if previous_intro is None:
                os.environ.pop(gui.SHOW_INTRO_ENV, None)

        # Create missing destinations before publishing parent links.
        def put_index(path, previous=None):
            condition = {"IfMatch": previous["ETag"]} if previous else {"IfNoneMatch": "*"}
            key = prefix + path.relative_to(public).as_posix()
            try:
                client.put_object(Bucket=bucket, Key=key, Body=path.read_bytes(), **condition, **HTML_HEADERS)
            except ClientError as error:
                if error.response["Error"]["Code"] in {"412", "PreconditionFailed", "ConditionalRequestConflict"}:
                    raise IndexChanged(f"S3 index changed before publication: {key}") from error
                raise

        navigation = [public / folder / name for folder in tree.force
                      for name in ("index.html", "latest/index.html")]
        pages = [path for path in navigation if path.is_file()]
        keys = {path.relative_to(public).as_posix() for path in pages}

        def publish_page(path):
            folder = path.parent.relative_to(public)
            if folder not in tree.force:
                return upload(path)
            put_index(path, tree.listings[folder][0].get(gui.INDEX_FILENAME))

        with protect_files(client, bucket, prefix, None, keys, transfers, backup / "navigation", navigation=tree):
            transfer_files(publish_page, pages)
            create_missing_pages(tree, missing)
        # A failed sidecar cleanup must not roll back an already linked report.
        cleanup.callback(retire_sidecars, tree, [*missing, *pages])

    def retire_sidecars(tree, paths):
        for path in paths:
            if path.parent.name == gui.LATEST_DIRNAME:
                continue
            folder = path.parent.relative_to(public)
            item = tree.listings[folder][0].get(gui.NAVIGATION_METADATA_FILENAME)
            if item:
                key = tree.key(folder, gui.NAVIGATION_METADATA_FILENAME)
                if legacy_navigation(client, bucket, key, item):
                    verify_index(client, bucket, tree.key(folder, gui.INDEX_FILENAME), path)
                    client.delete_object(Bucket=bucket, Key=key, IfMatch=item["ETag"])


    def delete(item):
        key, etag = item
        client.delete_object(Bucket=bucket, Key=prefix + key, IfMatch=etag)

    def prune(key, objects):
        current = {path.relative_to(public / key).as_posix()
                   for path in (public / key).rglob("*") if path.is_file()}
        transfer_files(delete, ((key + "/" + name, objects[name]["ETag"])
                                for name in sorted(objects.keys() - current)))

    history_scope = (group / "history").as_posix()
    with TemporaryDirectory() as directory, publish_lock(client, bucket, prefix, group=group):
        backup = Path(directory)
        tree = SparseTree(client, bucket, prefix, public, group, report_name)
        files, folders, _ = tree.list_folder(group)
        if ((files or folders) and (gui.INDEX_FILENAME not in files or gui.LATEST_DIRNAME not in folders)
                and head_if_present(client, bucket, prefix + PARENT_LOCK)):
            # A sibling may be completing legacy registration.
            with publish_lock(client, bucket, prefix, name=PARENT_LOCK):
                tree.list_folder(group)
        try:
            tree.read_rows(group)
        except IndexChanged:
            # A refresh committed its new page between LIST and GET.
            tree.check_unchanged()
        report_name = tree.select_snapshot(
            provider.job_id(), getattr(args, "report_name_format", None) or env_or("ALLURE_REPORT_NAME_FORMAT", "job"),
            os.environ.get("ALLURE_UPSTREAM_SHA", ""),
        )
        tree.preflight()
        scope = (group / report_name).as_posix()
        scopes = [history_scope, scope]
        previous = {key: inventory(client, bucket, prefix + key + "/", include_markers=True)
                    for key in scopes}
        if any(gui.report_name(Path(key.split("/", 1)[0])) or key.split("/", 1)[1] == gui.INDEX_FILENAME
               for key in previous[scope] if "/" in key):
            raise ValueError(f"Cannot replace a namespace with a report: {scope}")
        restore_history(history_scope, previous[history_scope])
        provider.build_report(public_dir=public, base_url=public_url,
                              public_title=args.public_title, skip_index=True,
                              snapshot_name="" if report_name.startswith("job_") else report_name)
        result = json.loads(output_file_path().read_text(encoding="utf-8"))
        snapshot = Path(result["snapshot_dir"])
        if snapshot != public / group / report_name or not (snapshot / "index.html").is_file():
            raise RuntimeError("Core did not produce a report inside the public tree")
        try:
            tree.check_unchanged()
        except IndexChanged:
            # A sibling may still be filling a missing legacy index. Distinguish
            # that transient state from an unmanaged edit before uploading.
            with publish_lock(client, bucket, prefix, name=PARENT_LOCK):
                tree.check_unchanged()
        for key, objects in previous.items():
            current = inventory(client, bucket, prefix + key + "/", include_markers=True)
            if fingerprint(current) != fingerprint(objects):
                raise RuntimeError("S3 report/history changed during generation; refusing to publish")

        files = {path.relative_to(snapshot).as_posix() for path in snapshot.rglob("*") if path.is_file()}
        # Reuse the marker already uploaded for this snapshot. No extra S3 object.
        marker = snapshot / gui.MODIFIED_AT_FILENAME
        with marker.open("a", encoding="utf-8") as stream:
            stream.write(f"\nfiles_sha256={retention.file_set_digest(files)}\n")
        history = public / history_scope
        trends = {path.relative_to(history).as_posix() for path in history.rglob("*") if path.is_file()}
        # On exit, undo failed writes first, unlock navigation, then prune
        # files superseded by this retry. Unlock and cleanup errors cannot undo a committed report.
        with ExitStack() as cleanup, ExitStack() as navigation:
            with protect_files(client, bucket, prefix + scope + "/", previous[scope],
                               files, transfers, backup / "snapshot"):
                # A live retry remains visible to a concurrent navigation refresh.
                # Commit the fields it reads together with the entry page.
                assets = files - {gui.INDEX_FILENAME}
                deferred = set()
                if gui.INDEX_FILENAME in previous[scope]:
                    deferred = assets & {gui.MODIFIED_AT_FILENAME, gui.SUMMARY_FILENAME}
                transfers.copy_files(snapshot, prefix + scope + "/", assets - deferred, upload=True)
                with protect_files(client, bucket, prefix + history_scope + "/", previous[history_scope],
                                   trends, transfers, backup / "history"):
                    transfers.copy_files(history, prefix + history_scope + "/", trends, upload=True)
                    if not deferred:
                        upload(snapshot / gui.INDEX_FILENAME)
                    if Path() in tree.force:
                        navigation.enter_context(publish_lock(client, bucket, prefix, name=PARENT_LOCK))
                    tree.restore()
                    if deferred:
                        for key in deferred:
                            upload(snapshot / key)
                        upload(snapshot / gui.INDEX_FILENAME)
                    publish_navigation(tree)

            cleanup.callback(prune, scope, previous[scope])
            cleanup.callback(prune, history_scope, previous[history_scope])

    if args.provider == "github":
        provider.write_outputs(public)
        provider.comment_pr()
    else:
        provider.comment_mr()
        provider.write_dotenv()
    print(f"Published Allure report to {result['report_url']}")


def cleanup(args, client):
    """Expire individual reports. Only the last one needs the structural lock."""
    bucket, prefix = storage_location(args.s3_uri)
    scope, _ = index_scope(args.path, "false")
    if not scope or not prefix:
        raise ValueError("Cleanup requires an exact namespace under a dedicated S3 prefix")
    group = Path(scope)
    cutoff = gui.parse_modified_at(args.before)
    if cutoff is None or cutoff.tzinfo is None:
        raise ValueError("--before must be an ISO 8601 timestamp with timezone")
    base = prefix + scope

    def listing(path):
        return directory_listing(client, bucket, path, raw=True, root=path == prefix)

    def contents(path):
        return inventory(client, bucket, path, include_markers=True)

    def checked_read(path, item):
        data, response = read_object(client, bucket, path)
        if response["ETag"] != item["ETag"]:
            raise RuntimeError(f"Changed during cleanup: {path}")
        return data

    def navigation(path, files):
        if "index.html" not in files:
            raise ValueError(f"Missing index in {path}. Run targeted refresh-gui")
        page = checked_read(path + "index.html", files["index.html"])
        legacy = None
        name = gui.NAVIGATION_METADATA_FILENAME
        if name in files:
            previous = legacy_navigation(client, bucket, path + name, files[name])
            if not previous:
                raise ValueError(f"Unrecognized sidecar in {path}")
            legacy = json.loads(previous[0])
        return retention.check_navigation(page, legacy)

    def managed(path, files, folders):
        if files.keys() - {"index.html", ".modified_at", gui.NAVIGATION_METADATA_FILENAME}:
            return False
        if ".modified_at" in files:
            marker = checked_read(path + ".modified_at", files[".modified_at"])
            if not gui.parse_modified_at(marker.decode().strip()):
                return False
        for name in folders:
            items = contents(path + name + "/")
            if name == "latest":
                if items.keys() != {"index.html"} or not gui.managed_alias(
                        checked_read(path + "latest/index.html", items["index.html"])):
                    return False
            elif name not in {"history", ".history"} or items.keys() - retention.HISTORY_FILES:
                return False
            else:
                for key, item in items.items():
                    data = checked_read(path + name + "/" + key, item)
                    if not isinstance(json.loads(data), dict if key == "history.json" else list):
                        return False
            files.update({name + "/" + key: item for key, item in items.items()})
        return True

    def remove(path, files):
        # A partial deletion must not look like a legacy report on the next run.
        for key in sorted(files, key=lambda k: (k == gui.INDEX_FILENAME, k == gui.MODIFIED_AT_FILENAME)):
            client.delete_object(Bucket=bucket, Key=path + key, IfMatch=files[key]["ETag"])

    def prepare_page(work, path, folder, record, children):
        live = {name for name in children if head_if_present(client, bucket, path + name + "/index.html")}
        if record["reports"] and live != children:
            raise ValueError(f"Incomplete retained report in {path}. Run targeted refresh-gui")
        aliases = {name for name in live if name not in record["reports"]
                   and head_if_present(client, bucket, path + name + "/latest/index.html")}
        return retention.render(Path(work), folder, record, live, aliases)

    def update_alias(path, folder, files, page):
        alias = "latest/index.html"
        new_alias = page.parent / alias
        desired = new_alias.read_bytes() if new_alias.exists() else gui.EMPTY_LATEST
        if alias in files:
            current = checked_read(path + alias, files[alias])
            # Scoped refresh uses absolute URLs, publication uses relative ones.
            target = desired.partition(b'<link rel="canonical" href="../')[2].partition(b'"')[0]
            absolute = current.partition(b'<link rel="canonical" href="')[2].partition(b'"')[0]
            same_target = (target and absolute.startswith((b"https://", b"http://"))
                           and absolute.endswith(b"/" + gui.link_for_path(folder).encode() + target))
            if current != desired and not same_target:
                client.put_object(Bucket=bucket, Key=path + alias, Body=desired,
                                  IfMatch=files[alias]["ETag"], **HTML_HEADERS)
        elif new_alias.exists():
            client.put_object(Bucket=bucket, Key=path + alias, Body=desired,
                              IfNoneMatch="*", **HTML_HEADERS)

    def update_index(path, files, page):
        key = path + "index.html"
        client.put_object(Bucket=bucket, Key=key, Body=page.read_bytes(),
                          IfMatch=files["index.html"]["ETag"], **HTML_HEADERS)
        sidecar = gui.NAVIGATION_METADATA_FILENAME
        if sidecar in files:
            verify_index(client, bucket, key, page)
            remove(path, {sidecar: files[sidecar]})

    def parent_plan():
        # Check every affected page before the first destructive operation.
        empty = []
        removed = group.name
        for parent in group.parents:
            path = prefix + (parent.as_posix() + "/" if parent.parts else "")
            files, folders = listing(path)
            record = navigation(path, files)
            if record["reports"] or removed not in folders:
                raise ValueError(f"Mixed or changed parent at {path}. Run targeted refresh-gui")
            folders.remove(removed)
            owned = files.copy()
            if parent.parts and folders <= {"latest"} and managed(path, owned, folders):
                empty.append((path, owned))
                removed = parent.name
                continue
            if "latest" in folders:
                item = head_if_present(client, bucket, path + "latest/index.html")
                if item and gui.managed_alias(checked_read(path + "latest/index.html", item)):
                    files["latest/index.html"] = item
            return empty, (path, parent, files, record, folders - gui.HIDDEN_INDEX_ENTRIES)

    with ExitStack() as locks:
        if args.apply:
            locks.enter_context(publish_lock(client, bucket, prefix, group=group))
        files, folders = listing(base)
        record = navigation(base, files)
        children = folders - {"history", ".history", "latest"}
        if any(not (name.startswith("job_") or gui.report_datetime(Path(name))) for name in children):
            print(f"WARNING: skipping mixed namespace {scope}", file=sys.stderr)
            return
        candidates = retention.select_expired(record, folders, cutoff)
        if not args.apply:
            for name in candidates:
                print(f"Candidate: {scope}{name}")
            return

        reports = {}
        for name in candidates:
            items = contents(base + name + "/")
            if not {gui.INDEX_FILENAME, gui.SUMMARY_FILENAME} <= items.keys():
                raise ValueError(f"Incomplete report: {name}. Restore the snapshot before retrying cleanup")
            marker = items.get(gui.MODIFIED_AT_FILENAME)
            if not marker:
                print(f"WARNING: keeping {scope}{name} without .modified_at", file=sys.stderr)
                continue
            if marker["Size"] > MAX_TIMESTAMP_BYTES:
                raise ValueError(f"Oversized report marker: {name}")
            raw = checked_read(base + name + "/" + gui.MODIFIED_AT_FILENAME, marker).decode()
            if not retention.verify_file_set(items, name, raw):
                print(f"WARNING: keeping {scope}{name} without files_sha256", file=sys.stderr)
                continue
            row = record["reports"][name]
            if (raw.partition("\n")[0].strip() != row["modified_at"]
                    or gui.report_id_from_marker(raw) != row.get("report_id", "")):
                raise ValueError(f"Stale report metadata for {name}. Run targeted refresh-gui")
            reports[name] = items
            print(f"Expired: {scope}{name}")
        if not reports:
            return

        remaining = children - reports.keys()
        if not remaining:
            locks.enter_context(publish_lock(client, bucket, prefix, name=PARENT_LOCK))
        owned = files.copy()
        services = folders - children if not remaining else folders & {"latest"}
        if not managed(base, owned, services):
            raise ValueError(f"Unknown objects in {scope}, refusing removal")
        if remaining:
            if listing_version(listing(base)) != listing_version((files, folders)):
                raise RuntimeError(f"Namespace changed during cleanup: {scope}")
            for name, items in reports.items():
                if fingerprint(items) != fingerprint(contents(base + name + "/")):
                    raise RuntimeError(f"Report changed during cleanup: {name}")
            survivor = base, group, owned, record, remaining
        else:
            empty, survivor = parent_plan()
            expected = {name + "/" + key: item for name, items in reports.items() for key, item in items.items()}
            if fingerprint(contents(base)) != fingerprint(owned | expected):
                raise RuntimeError(f"Namespace changed during cleanup: {scope}")
        path, folder, pages, state, live = survivor
        work = locks.enter_context(TemporaryDirectory())
        page = prepare_page(work, path, folder, state, live)
        # Repair stale redirects first. Keep the old table if removal fails.
        update_alias(path, folder, pages, page)
        for name, items in reports.items():
            remove(base + name + "/", items)
        if not remaining:
            remove(base, owned)
            if contents(base):
                raise RuntimeError(f"Namespace no longer empty: {scope}")
            for parent, managed_files in empty:
                if fingerprint(contents(parent)) != fingerprint(managed_files):
                    raise RuntimeError(f"Parent changed during cleanup: {parent}")
                remove(parent, managed_files)
                if contents(parent):
                    raise RuntimeError(f"Parent no longer empty: {parent}")
        update_index(path, pages, page)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    for name, help_text in (("index", "Prepare a navigation preview and rollback plan"),
                            ("refresh-gui", "Explicitly refresh GUI across the selected archive")):
        index = commands.add_parser(name, help=help_text)
        index.add_argument("--s3-uri", required=True)
        index.add_argument("--path", default=os.environ.get("ALLURE_INDEX_PATH"))
        index.add_argument("--recursive", choices=("true", "false"), default=os.environ.get("ALLURE_INDEX_RECURSIVE"))
        index.add_argument("--public-url", required=True)
        index.add_argument("--output-dir", required=True)
        index.add_argument("--public-title", default=os.environ.get("ALLURE_HISTORY_PUBLIC_TITLE", "allure-history"))
    clean = commands.add_parser("cleanup", help="List cleanup candidates in one S3 namespace")
    clean.add_argument("--s3-uri", required=True)
    clean.add_argument("--path", required=True)
    clean.add_argument("--before", required=True, help="Exclusive ISO 8601 cutoff with timezone")
    clean.add_argument("--apply", action="store_true", help="Remove expired reports")
    job = commands.add_parser("publish-job", help="Restore, generate, retain and publish reports using S3 storage")
    job.add_argument("--provider", choices=("gitlab", "github"), required=True)
    job.add_argument("--s3-uri", required=True)
    job.add_argument("--public-url", required=True)
    job.add_argument("--report-name-format", choices=("job", "datetime", "datetime-hash"))
    job.add_argument("--public-dir", default="allure-s3/public")
    job.add_argument("--public-title", default=os.environ.get("ALLURE_HISTORY_PUBLIC_TITLE", "allure-history"))
    for name in ("publish", "rollback"):
        command = commands.add_parser(name)
        command.add_argument("--plan", type=Path, required=True)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    import boto3

    try:
        if args.command == "publish-job":
            publish_job(args)
            return 0
        client = boto3.client("s3")
        if args.command == "cleanup":
            try:
                cleanup(args, client)
            except (OSError, ValueError, RuntimeError, BotoCoreError, ClientError) as error:
                raise RuntimeError(f"{args.path}: {error}") from error
        elif args.command in {"index", "refresh-gui"}:
            plan = prepare(args, client)
            if args.command == "refresh-gui":
                apply_plan(plan, client)
        else:
            apply_plan(args.plan.resolve(), client, rollback=args.command == "rollback")
        return 0
    except subprocess.CalledProcessError as error:
        print(f"{error.cmd[0]} exited with status {error.returncode}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, BotoCoreError, ClientError) as error:
        print(f"allure-history-s3: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
