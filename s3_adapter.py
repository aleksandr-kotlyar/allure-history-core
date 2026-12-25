"""Publish Allure report history and manage navigation in S3-compatible storage."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
import re
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
import subprocess
import sys
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError

from allure_history import http_base_url, index_reports
from ci_adapter import env_or, output_file_path, report_group, report_name as job_report_name
import generate_index as gui
from prune_reports import DEFAULT_REPORTS_TO_KEEP, validate_retention
from s3_transfer import HTML_HEADERS, ReportTransfers
from s3_tree import (GROUP_LOCKS, LOCK_DIR, LOCK_NAME, MAX_NAVIGATION_BYTES, SparseTree,
                     inventory, object_exists, relative_key)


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
    for key in objects:
        parts = PurePosixPath(key).parts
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
        if (gui.job_id(Path(parent.name)) is not None
                or gui.report_datetime(Path(parent.name)) is not None
                or parent.as_posix() in markers):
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
            if not gui.read_modified_at(local):
                # Use the object's actual modification time, never the download time.
                (local / gui.MODIFIED_AT_FILENAME).write_text(objects[key]["LastModified"].isoformat())
    # Keep empty neighbouring navigation groups, without traversing report internals.
    for key in objects:
        path = PurePosixPath(key)
        if any(parent.name.startswith("job_") and (parent / gui.INDEX_FILENAME).as_posix() not in objects
               for parent in path.parents):
            continue
        if any(parent.as_posix() in report_paths for parent in path.parents):
            continue
        if path.name == gui.INDEX_FILENAME:
            (source / path.parent).mkdir(parents=True, exist_ok=True)
        for position, part in enumerate(path.parts[:-1]):
            if part in {".history", "history"}:
                (source / PurePosixPath(*path.parts[:position])).mkdir(parents=True, exist_ok=True)
                break
    source.mkdir(parents=True, exist_ok=True)
    return reports


def save_plan(path: Path, plan: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def prepare(args, client) -> Path:
    bucket, prefix = storage_location(args.s3_uri)
    http_base_url(args.public_url)
    output = Path(args.output_dir).resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("--output-dir must be empty; use a new directory for each plan")
    output.mkdir(parents=True, exist_ok=True)
    objects = inventory(client, bucket, prefix, root=True)
    validate_navigation_root(prefix, objects)
    reports = materialize(client, bucket, prefix, objects, output / "source")
    title = args.public_title
    intro = os.environ.get(gui.SHOW_INTRO_ENV)
    try:
        if intro is None:
            os.environ[gui.SHOW_INTRO_ENV] = "false"
        index_reports(argparse.Namespace(public_dir=str(output / "source"),
                                         output_dir=str(output / "public"),
                                         report_base_url=args.public_url, public_title=title),
                      static_parents=True)
    finally:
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
            body, response = read_object(client, bucket, prefix + key)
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
    reports = set(plan["reports"])
    pages = set()
    for entry in plan["operations"]:
        key = relative_key(entry["key"])
        parts = PurePosixPath(key).parts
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
    value = env_or("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "300")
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


@contextmanager
def publish_lock(client, bucket: str, prefix: str, *, name=LOCK_NAME, gate=None):
    key = prefix + name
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
            if gate is not None and object_exists(client, bucket, gate):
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
                yield
                return


def apply_plan(path: Path, client, *, rollback: bool = False) -> None:
    plan = load_plan(path)
    bucket, prefix = storage_location(plan["s3_uri"])
    if not rollback and plan["version"] == 1:
        raise ValueError("Version 1 plans cannot verify unchanged indexes; create a new plan")
    if not rollback and plan["state"] != "prepared":
        raise ValueError("Plan was already attempted; roll it back or create a new plan")
    with navigation_lock(client, bucket, prefix):
        objects = inventory(client, bucket, prefix, root=True)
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
def protect_snapshot(client, bucket, prefix, previous, files, transfers):
    """Keep a local undo copy only when replacing a published snapshot."""
    if "index.html" not in previous:
        yield
        return

    with TemporaryDirectory() as directory:
        backup = Path(directory)
        headers = {}

        def save_headers(key):
            meta = client.head_object(Bucket=bucket, Key=prefix + key, IfMatch=previous[key]["ETag"])
            headers[key] = {k: meta[k] for k in BACKUP_HEADERS if k in meta}

        replaced = files & previous.keys()
        transfer_files(save_headers, replaced)
        transfers.copy_files(backup, prefix, replaced, upload=False)
        try:
            yield
        except Exception:
            # All in-flight transfers have stopped. Include writes whose response was lost.
            current = inventory(client, bucket, prefix)

            def restore(key):
                if key in headers:
                    transfers.upload(backup / key, prefix + key, headers[key])
                elif key in current:
                    client.delete_object(Bucket=bucket, Key=prefix + key, IfMatch=current[key]["ETag"])

            transfer_files(restore, files - {"index.html"})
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
            page = tree.head_entry_page(folder)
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


@contextmanager
def report_branding(title):
    previous_intro = os.environ.get(gui.SHOW_INTRO_ENV)
    previous_title = gui.PUBLIC_TITLE
    try:
        os.environ.setdefault(gui.SHOW_INTRO_ENV, "false")
        gui.PUBLIC_TITLE = title
        yield
    finally:
        gui.PUBLIC_TITLE = previous_title
        if previous_intro is None:
            os.environ.pop(gui.SHOW_INTRO_ENV, None)


def publish_navigation(tree, upload):
    """Read shared links after upload and commit the group page last for retries."""
    client, bucket, prefix = tree.client, tree.bucket, tree.prefix
    public, group = tree.public, tree.group
    with nullcontext() if tree.registered else publish_lock(client, bucket, prefix, name=PARENT_LOCK):
        parents, missing = [], []
        if not tree.registered:
            navigation = SparseTree(client, bucket, prefix, public, group, tree.report_name, tree.keep)
            navigation.restore_parents()
            for folder in group.parents:
                gui.index_folder(public / folder, root=public, static_parents=True)
            missing = navigation.missing_navigation()
            navigation.check_unchanged()
            parents = [public / folder / name for folder in group.parents
                       for name in ("index.html", "latest/index.html") if (public / folder / name).is_file()]
            transfer_files(upload, parents)
            create_missing_pages(navigation, missing)
            tree.listings.update(navigation.listings)

        pages = [public / group / name for name in ("index.html", "latest/index.html", ".modified_at")]
        transfer_files(upload, pages)
        for path in [*missing, *parents, *pages]:
            if path.name != gui.INDEX_FILENAME or path.parent.name == gui.LATEST_DIRNAME:
                continue
            folder = path.parent.relative_to(public)
            item = tree.listings[folder][0].get(gui.NAVIGATION_METADATA_FILENAME)
            if item:
                key = tree.key(folder, gui.NAVIGATION_METADATA_FILENAME)
                if legacy_navigation(client, bucket, key, item):
                    verify_index(client, bucket, tree.key(folder, gui.INDEX_FILENAME), path)
                    client.delete_object(Bucket=bucket, Key=key, IfMatch=item["ETag"])


def publish_job(args, client, credentials=None) -> None:
    if args.provider == "github":
        import github_adapter as provider
    else:
        import gitlab_adapter as provider

    bucket, prefix = storage_location(args.s3_uri)
    if not prefix:
        raise ValueError("Report publication requires a dedicated, non-root S3 prefix")
    public_url = http_base_url(args.public_url)
    keep = int(env_or("REPORTS_TO_KEEP", str(DEFAULT_REPORTS_TO_KEEP)))
    validate_retention(keep)
    provider.validate_runtime_commands()
    provider.ensure_results_present()
    public = Path(args.public_dir).resolve()
    if public.exists() and any(public.iterdir()):
        raise ValueError("--public-dir must be empty; use a clean report workspace")
    public.mkdir(parents=True, exist_ok=True)
    transfers = ReportTransfers(client, bucket, credentials)
    group = report_group(provider.report_branch())
    report_name = job_report_name(provider.job_id())

    def upload(path):
        transfers.upload(path, prefix + path.relative_to(public).as_posix())

    if group.parts[0] == LOCK_DIR:
        raise ValueError("The S3 lock directory is reserved")
    with publish_lock(client, bucket, prefix, name=GROUP_LOCKS + group.as_posix(),
                      gate=prefix + LOCK_NAME), report_branding(args.public_title):
        tree = SparseTree(client, bucket, prefix, public, group, report_name, keep)
        files, folders = tree.list_folder(group)
        new_group = not files and not folders
        # A previous registration might still be repairing a partial group.
        if not new_group and (gui.INDEX_FILENAME not in files or gui.LATEST_DIRNAME not in folders):
            with publish_lock(client, bucket, prefix, name=PARENT_LOCK):
                files, folders = tree.list_folder(group)
        tree.restore_group((files, folders))

        if not tree.registered:
            parent_indexes = tree.validate_parent_paths()

        # Recursive listings are limited to data we replace or explicitly expire.
        scopes = [(group / "history").as_posix(), (group / report_name).as_posix()]
        scopes.extend((group / name).as_posix() for name in sorted(tree.expired))
        previous = {scope: inventory(client, bucket, prefix + scope + "/", include_markers=True)
                    for scope in scopes}
        for name in tree.expired:
            if gui.INDEX_FILENAME not in previous[(group / name).as_posix()]:
                raise RuntimeError(f"Refusing to prune incomplete {group / name}; run refresh-gui")
        history_scope = (group / "history").as_posix()
        history = public / history_scope
        history_prefix = prefix + history_scope + "/"
        transfers.copy_files(history, history_prefix,
                             (key for key in previous[history_scope] if key and not key.endswith("/")),
                             upload=False)
        provider.build_report(public_dir=public, base_url=public_url,
                              public_title=args.public_title, skip_index=True)
        gui.index_folder(public / group, root=public, static_parents=True)
        result = json.loads(output_file_path().read_text(encoding="utf-8"))
        snapshot = Path(result["snapshot_dir"])
        if snapshot != public / group / report_name or not (snapshot / "index.html").is_file():
            raise RuntimeError("Core did not produce a report inside the public tree")
        tree.check_unchanged()
        if not new_group and not tree.registered:
            # Validate legacy caches before replacing live data. The actual
            # registration must use fresh listings after the upload.
            with TemporaryDirectory() as scratch:
                legacy = SparseTree(client, bucket, prefix, Path(scratch), group, report_name, keep)
                legacy.restore_parents()
                legacy.check_parent_indexes(parent_indexes)
        for scope, objects in previous.items():
            current = inventory(client, bucket, prefix + scope + "/", include_markers=True)
            if fingerprint(current) != fingerprint(objects):
                raise RuntimeError("S3 report/history changed during generation; refusing to publish")

        # Publish report assets before its entry page, and prune only after navigation succeeds.
        scope = (group / report_name).as_posix()
        files = {path.relative_to(snapshot).as_posix() for path in snapshot.rglob("*") if path.is_file()}
        if tree.retry_page is not None:
            client.put_object(Bucket=bucket, **tree.retry_page, **HTML_HEADERS)
        snapshot_prefix = prefix + scope + "/"
        with protect_snapshot(client, bucket, snapshot_prefix, previous[scope], files, transfers):
            transfers.copy_files(snapshot, snapshot_prefix, files - {"index.html"}, upload=True)
            upload(snapshot / "index.html")
        transfers.copy_files(history, history_prefix,
                             (path.relative_to(history).as_posix() for path in history.rglob("*") if path.is_file()),
                             upload=True)
        publish_navigation(tree, upload)

        def delete(item):
            key, etag = item
            client.delete_object(Bucket=bucket, Key=prefix + key, IfMatch=etag)

        for scope, objects in previous.items():
            current = {path.relative_to(public / scope).as_posix()
                       for path in (public / scope).rglob("*") if path.is_file()}
            transfer_files(delete, ((scope + "/" + key, objects[key]["ETag"])
                                    for key in sorted(objects.keys() - current)))

    if args.provider == "github":
        provider.write_outputs(public)
        provider.comment_pr()
    else:
        provider.comment_mr()
    print(f"Published Allure report to {result['report_url']}")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    for name, help_text in (("index", "Prepare a navigation preview and rollback plan"),
                            ("refresh-gui", "Explicitly refresh GUI across the selected archive")):
        index = commands.add_parser(name, help=help_text)
        index.add_argument("--s3-uri", required=True)
        index.add_argument("--public-url", required=True)
        index.add_argument("--output-dir", required=True)
        index.add_argument("--public-title", default=os.environ.get("ALLURE_HISTORY_PUBLIC_TITLE", "allure-history"))
    job = commands.add_parser("publish-job", help="Restore, generate, retain and publish reports using S3 storage")
    job.add_argument("--provider", choices=("gitlab", "github"), required=True)
    job.add_argument("--s3-uri", required=True)
    job.add_argument("--public-url", required=True)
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
            session = boto3.Session()
            publish_job(args, session.client("s3"), session.get_credentials())
            return 0
        client = boto3.client("s3")
        if args.command in {"index", "refresh-gui"}:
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
