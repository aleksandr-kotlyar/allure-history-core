"""Publish Allure report history and manage navigation in S3-compatible storage."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, closing, contextmanager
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
from s3_tree import (GROUP_LOCKS, LOCK_DIR, IndexChanged, MAX_NAVIGATION_BYTES, SparseTree,
                     directory_listing, head_if_present, inventory, relative_key)

PARENT_LOCK = LOCK_DIR + "/parents"
BACKUP_HEADERS = ("ContentType", "CacheControl", "ContentEncoding", "ContentDisposition",
                  "ContentLanguage", "Metadata", "WebsiteRedirectLocation")


def navigation_headers(key: str) -> dict:
    if PurePosixPath(key).name == gui.NAVIGATION_METADATA_FILENAME:
        return {"ContentType": "application/json", "CacheControl": "no-cache"}
    return HTML_HEADERS


def legacy_navigation(client, bucket, key, item) -> dict | None:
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
    return record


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


def fingerprint(objects: dict) -> str:
    values = sorted((key, item["ETag"]) for key, item in objects.items())
    return sha256(json.dumps(values).encode()).hexdigest()


def read_object(client, bucket: str, key: str) -> tuple[bytes, dict]:
    response = client.get_object(Bucket=bucket, Key=key)
    try:
        return response["Body"].read(), response
    finally:
        response["Body"].close()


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
def publish_lock(client, bucket: str, key: str):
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
            yield
            return
        finally:
            client.delete_object(Bucket=bucket, Key=key, IfMatch=response["ETag"])


def transfer_files(operation, files) -> None:
    with ThreadPoolExecutor(max_workers=8) as executor:
        for _ in executor.map(operation, files):
            pass


@contextmanager
def protect_files(client, bucket, prefix, headers, files, transfers, backup, *, navigation=None):
    """Restore shared history or navigation, including writes whose response was lost."""
    def save_page(key):
        path = backup / key
        folder = Path(key).parent
        cached = navigation.listings.get(folder, ({},))[0].get(gui.INDEX_FILENAME)
        # A sibling may have updated the parent index since preflight.
        version = (prefix + key, cached["ETag"]) if cached else None
        if version in navigation.page_headers:
            meta = navigation.page_headers[version]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(navigation.navigation_bytes[version])
        else:
            meta = transfers.download_backup(prefix + key, path, cached)
            if meta is None:
                return
        headers[key] = {k: meta[k] for k in BACKUP_HEADERS if k in meta}

    if navigation is not None:
        transfer_files(save_page, files)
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
        files = [key for key in objects if key and not key.endswith("/")]
        if not files:
            legacy = prefix + (group / ".history").as_posix() + "/"
            transfers.copy_files(public / scope, legacy, inventory(client, bucket, legacy), upload=False)
            return {}

        # Keep the original bytes and headers together. Allure replaces its local copy.
        headers = {}

        def download(key):
            meta = transfers.download_backup(prefix + scope + "/" + key, backup / "history" / key, objects[key])
            headers[key] = {k: meta[k] for k in BACKUP_HEADERS if k in meta}

        transfer_files(download, files)
        shutil.copytree(backup / "history", public / scope)
        return headers

    def upload(path):
        transfers.upload(path, prefix + path.relative_to(public).as_posix())

    def publish_report_navigation(tree):
        previous_intro = os.environ.get(gui.SHOW_INTRO_ENV)
        previous_title = gui.PUBLIC_TITLE
        try:
            os.environ.setdefault(gui.SHOW_INTRO_ENV, "false")
            gui.PUBLIC_TITLE = args.public_title
            for folder in sorted(tree.force, key=lambda value: len(value.parts), reverse=True):
                gui.index_folder(public / folder, root=public, default_ns=tree.defaults.get(folder, ""),
                                 cached_reports=tree.retained if folder == group else None)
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

        with protect_files(client, bucket, prefix, {}, keys, transfers, backup / "navigation", navigation=tree):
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

    def delete_files(scope, objects, names):
        def delete(name):
            client.delete_object(Bucket=bucket, Key=prefix + scope + "/" + name, IfMatch=objects[name]["ETag"])

        transfer_files(delete, sorted(names))

    history_scope = (group / "history").as_posix()
    with TemporaryDirectory() as directory, publish_lock(client, bucket, group_lock_key(prefix, group)):
        backup = Path(directory)
        tree = SparseTree(client, bucket, prefix, public, group, report_name)
        files, folders, _ = tree.list_folder(group)
        if ((files or folders) and (gui.INDEX_FILENAME not in files or gui.LATEST_DIRNAME not in folders)
                and head_if_present(client, bucket, prefix + PARENT_LOCK)):
            # A sibling may be completing legacy registration.
            with publish_lock(client, bucket, prefix + PARENT_LOCK):
                tree.list_folder(group)
        try:
            tree.read_rows(group)
        except IndexChanged:
            # The index changed between LIST and GET.
            tree.check_unchanged()
        report_name = tree.select_snapshot(
            provider.job_id(), getattr(args, "report_name_format", None) or env_or("ALLURE_REPORT_NAME_FORMAT", "job"),
            os.environ.get("ALLURE_UPSTREAM_SHA", ""),
        )
        indexed = tree.preflight()
        scope = (group / report_name).as_posix()
        scopes = [history_scope, scope]
        previous = {key: inventory(client, bucket, prefix + key + "/", include_markers=True)
                    for key in scopes}
        history_headers = restore_history(history_scope, previous[history_scope])
        provider.build_report(public_dir=public, base_url=public_url,
                              public_title=args.public_title, skip_index=True,
                              snapshot_name="" if report_name.startswith("job_") else report_name)
        result = json.loads(output_file_path().read_text(encoding="utf-8"))
        snapshot = Path(result["snapshot_dir"])
        if snapshot != public / group / report_name or not (snapshot / "index.html").is_file():
            raise RuntimeError("Core did not produce a report inside the public tree")
        if not indexed:
            try:
                tree.check_unchanged()
            except IndexChanged:
                # A sibling may still be filling a missing legacy index. Distinguish
                # that transient state from an unmanaged edit before uploading.
                with publish_lock(client, bucket, prefix + PARENT_LOCK):
                    tree.check_unchanged()
            for key, objects in previous.items():
                current = inventory(client, bucket, prefix + key + "/", include_markers=True)
                if fingerprint(current) != fingerprint(objects):
                    raise RuntimeError("S3 report/history changed during generation; refusing to publish")

        files = {path.relative_to(snapshot).as_posix() for path in snapshot.rglob("*") if path.is_file()}
        history = public / history_scope
        trends = {path.relative_to(history).as_posix() for path in history.rglob("*") if path.is_file()}
        # On exit, undo failed writes first, unlock navigation, then prune
        # files superseded by this retry. Unlock and cleanup errors cannot undo a committed report.
        with ExitStack() as cleanup, ExitStack() as navigation:
            live = gui.INDEX_FILENAME in previous[scope]
            try:
                # A sibling registering a new group may read this report.
                # Defer the visible metadata until the entry page is ready.
                assets = files - {gui.INDEX_FILENAME}
                deferred = set()
                if live:
                    deferred = assets & {gui.MODIFIED_AT_FILENAME, gui.SUMMARY_FILENAME}
                transfers.copy_files(snapshot, prefix + scope + "/", assets - deferred, upload=True)
                with protect_files(client, bucket, prefix + history_scope + "/", history_headers,
                                   trends, transfers, backup / "history"):
                    transfers.copy_files(history, prefix + history_scope + "/", trends, upload=True)
                    if not deferred:
                        upload(snapshot / gui.INDEX_FILENAME)
                    if Path() in tree.force:
                        navigation.enter_context(publish_lock(client, bucket, prefix + PARENT_LOCK))
                    if not indexed:
                        tree.restore()
                    gui.validate_namespace(public, group)
                    if deferred:
                        for key in deferred:
                            upload(snapshot / key)
                        upload(snapshot / gui.INDEX_FILENAME)
                    publish_report_navigation(tree)
            except Exception:
                # A new report must stay out of subsequent listings. An existing
                # report is repaired by re-running the same publication.
                if not live:
                    uploaded = inventory(client, bucket, prefix + scope + "/")
                    created = (uploaded.keys() & files) - previous[scope].keys()
                    delete_files(scope, uploaded, created)
                raise

            cleanup.callback(delete_files, scope, previous[scope], previous[scope].keys() - files)
            cleanup.callback(delete_files, history_scope, previous[history_scope], previous[history_scope].keys() - trends)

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
    path = args.path
    if not prefix or not path or path != path.strip() or any(c in path for c in "*?[]"):
        raise ValueError("Cleanup requires an exact namespace under a dedicated S3 prefix")
    group = report_group_path(path, "", "")
    if group.parts[0] == LOCK_DIR:
        raise ValueError("The S3 lock directory is reserved")
    scope = group.as_posix() + "/"
    cutoff = gui.parse_modified_at(args.before)
    if cutoff is None or cutoff.tzinfo is None:
        raise ValueError("--before must be an ISO 8601 timestamp with timezone")
    base = prefix + scope
    parent_path = base.removesuffix(group.name + "/")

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
            raise ValueError(f"Missing index in {path}")
        page = checked_read(path + "index.html", files["index.html"])
        legacy = None
        name = gui.NAVIGATION_METADATA_FILENAME
        if name in files:
            legacy = legacy_navigation(client, bucket, path + name, files[name])
            if not legacy:
                raise ValueError(f"Unrecognized sidecar in {path}")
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
        # Keep each entry page until its assets have been deleted.
        for key in sorted(files, key=lambda k: (k == gui.INDEX_FILENAME, k == gui.MODIFIED_AT_FILENAME)):
            client.delete_object(Bucket=bucket, Key=path + key, IfMatch=files[key]["ETag"])

    def update_alias(path, folder, files, page):
        alias = "latest/index.html"
        new_alias = page.parent / alias
        desired = new_alias.read_bytes() if new_alias.exists() else gui.EMPTY_LATEST
        if alias in files:
            current = checked_read(path + alias, files[alias])
            # Earlier indexes may use absolute URLs for the same report.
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

    def prepare_parent(work, files, folders, record):
        if record["reports"]:
            raise ValueError(f"Mixed parent at {parent_path}")
        if "latest" in folders:
            key = parent_path + "latest/index.html"
            item = head_if_present(client, bucket, key)
            if item and gui.managed_alias(checked_read(key, item)):
                files["latest/index.html"] = item
        siblings = folders - gui.HIDDEN_INDEX_ENTRIES - {group.name}
        live = {name for name in siblings if head_if_present(client, bucket, parent_path + name + "/index.html")}
        aliases = {name for name in live if head_if_present(client, bucket, parent_path + name + "/latest/index.html")}
        return retention.render(Path(work), group.parent, record, live, aliases)

    def finish_parent_update():
        # A previous cleanup may have removed the namespace before its parent PUT failed.
        files, folders = listing(parent_path)
        if group.name in folders:
            raise ValueError(f"Missing index in {base}")
        if "index.html" not in files:
            return
        record = navigation(parent_path, files)
        if record.get("links", {}).get(group.name) != "namespace":
            return
        with (publish_lock(client, bucket, group_lock_key(prefix, group)),
              publish_lock(client, bucket, prefix + PARENT_LOCK),
              TemporaryDirectory() as work):
            if listing(parent_path) != (files, folders):
                raise RuntimeError(f"Parent changed during cleanup: {parent_path}")
            page = prepare_parent(work, files, folders, record)
            update_alias(parent_path, group.parent, files, page)
            update_index(parent_path, files, page)

    # A preview or a no-op cleanup needs only the namespace index.
    try:
        response = client.get_object(Bucket=bucket, Key=base + "index.html")
    except ClientError as error:
        if error.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}:
            if args.apply:
                return finish_parent_update()
            raise ValueError(f"Missing index in {base}") from error
        raise
    with closing(response["Body"]) as stream:
        raw = gui.read_inline(stream)
    if raw is not None:
        record = retention.validate_navigation(json.loads(raw))
        index_etag = response["ETag"]
    else:
        # Legacy metadata lives in a separate object. Recheck both under the lock.
        record = navigation(base, listing(base)[0])
        index_etag = None
    candidates = retention.select_expired(record, None, cutoff)
    if not args.apply or not candidates:
        for name in candidates:
            print(f"Candidate: {scope}{name}")
        return

    with ExitStack() as locks:
        locks.enter_context(publish_lock(client, bucket, group_lock_key(prefix, group)))
        files, folders = listing(base)
        children = folders - {"history", ".history", "latest"}
        if any(not gui.report_name(Path(name)) for name in children):
            print(f"WARNING: skipping mixed namespace {scope}", file=sys.stderr)
            return
        # A publisher can finish between the first GET and the lock.
        if (index_etag is None or files.get("index.html", {}).get("ETag") != index_etag
                or gui.NAVIGATION_METADATA_FILENAME in files):
            record = navigation(base, files)
            candidates = retention.select_expired(record, None, cutoff)
        if not candidates:
            return

        # A previous attempt may have deleted some expired prefixes before
        # updating the index. All other prefixes must still match.
        retention.check_reports(record, folders.union(candidates))
        remaining = children.difference(candidates)
        if not remaining:
            locks.enter_context(publish_lock(client, bucket, prefix + PARENT_LOCK))
        services = folders - children if not remaining else folders & {"latest"}
        if not managed(base, files, services):
            raise ValueError(f"Unknown objects in {scope}, refusing removal")
        # Validate and render before deleting anything. Only publish after deletion succeeds.
        work = locks.enter_context(TemporaryDirectory())
        if remaining:
            path, folder, pages = base, group, files
            page = retention.render(Path(work), group, record, remaining, set())
        else:
            path, folder = parent_path, group.parent
            pages, siblings = listing(path)
            if group.name not in siblings:
                raise ValueError(f"Changed parent at {path}")
            page = prepare_parent(work, pages, siblings, navigation(path, pages))
        for name in candidates:
            if name in children:
                report = base + name + "/"
                remove(report, contents(report))
                print(f"Expired: {scope}{name}")

        if not remaining:
            remove(base, files)
            if contents(base):
                raise RuntimeError(f"Namespace no longer empty: {scope}")
        update_alias(path, folder, pages, page)
        update_index(path, pages, page)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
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
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    import boto3

    try:
        if args.command == "publish-job":
            publish_job(args)
            return 0
        client = boto3.client("s3")
        try:
            cleanup(args, client)
        except (OSError, ValueError, RuntimeError, BotoCoreError, ClientError) as error:
            raise RuntimeError(f"{args.path}: {error}") from error
        return 0
    except subprocess.CalledProcessError as error:
        print(f"{error.cmd[0]} exited with status {error.returncode}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, BotoCoreError, ClientError) as error:
        print(f"allure-history-s3: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
