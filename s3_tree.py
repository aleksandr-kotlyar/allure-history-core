"""Read the navigation metadata needed by an incremental S3 publisher."""

from __future__ import annotations

from contextlib import closing
from io import BytesIO
import json
from pathlib import Path

from botocore.exceptions import ClientError

import generate_index as gui
from prune_reports import job_id as retention_id


LOCK_NAME = ".allure-history-index.lock"
LOCK_DIR = ".allure-history-locks"
GROUP_LOCKS = LOCK_DIR + "/groups/"


def object_exists(client, bucket, key):
    try:
        client.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            return False
        raise
    return True


def relative_key(key: str) -> str:
    parts = key.split("/")
    if (not key or any(part in {"", ".", ".."} for part in parts)
            or "\\" in key or any(ord(char) < 32 for char in key)):
        raise ValueError(f"Unsafe relative object key: {key!r}")
    return key


def inventory(client, bucket: str, prefix: str, *, include_markers: bool = False, root: bool = False) -> dict:
    objects = {}
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item["Key"][len(prefix):]
            if not key or key.endswith("/"):
                if include_markers:
                    if key:
                        relative_key(key.removesuffix("/"))
                    objects[key] = item
            elif not root or (key != LOCK_NAME and not key.startswith(LOCK_DIR + "/")):
                objects[relative_key(key)] = item
    return objects


def directory_listing(client, bucket: str, prefix: str) -> tuple[dict, set[str]]:
    """List one level; S3 collapses report assets into CommonPrefixes."""
    files, folders = {}, set()
    pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix, Delimiter="/")
    for page in pages:
        for item in page.get("Contents", []):
            key = item["Key"][len(prefix):]
            if key and not key.endswith("/"):
                files[relative_key(key)] = item
        for item in page.get("CommonPrefixes", []):
            key = relative_key(item["Prefix"][len(prefix):].removesuffix("/"))
            if "/" in key:
                raise ValueError(f"Expected one directory level: {key!r}")
            folders.add(key)
    return files, folders


def listing_version(listing: tuple[dict, set[str]]) -> tuple:
    files, folders = listing
    return sorted((key, item["ETag"]) for key, item in files.items()), sorted(folders)


MAX_NAVIGATION_BYTES = 32_000_000


def read_inline(stream) -> bytes | None:
    # The marker precedes all variable content. Stop before buffering a large table.
    _, marker, start = stream.read(512).partition(gui.NAVIGATION_TAG.encode())
    if not marker:
        return None
    data = bytearray(start)
    closing = b"</script>"
    end = data.find(closing)
    while end < 0:
        if len(data) > MAX_NAVIGATION_BYTES + len(closing):
            raise ValueError("Oversized embedded navigation metadata")
        chunk = stream.read(8192)
        if not chunk:
            raise ValueError("Incomplete embedded navigation metadata")
        offset = len(data) - len(closing) + 1
        data.extend(chunk)
        end = data.find(closing, max(0, offset))
    return bytes(data[:end])


def valid_row(row: object) -> bool:
    if (not isinstance(row, dict) or not isinstance(row.get("modified_at"), str)
            or not gui.parse_modified_at(row["modified_at"])
            or "statistic" not in row or "duration" not in row):
        return False
    counts, duration = row["statistic"], row["duration"]
    if counts is None:
        return duration is None
    return (isinstance(counts, dict) and "total" in counts
            and counts.keys() <= {"total", *gui.SUMMARY_STATUSES}
            and all(type(value) is int and value >= 0 for value in counts.values())
            and (duration is None or gui.numeric_value(duration) is not None))


def restore_row(report: Path, row: dict) -> None:
    """Give the existing renderer the same local inputs as live discovery."""
    (report / "widgets").mkdir(parents=True, exist_ok=True)
    (report / gui.INDEX_FILENAME).touch()
    (report / gui.MODIFIED_AT_FILENAME).write_text(row["modified_at"], encoding="utf-8")
    if row["statistic"] is not None:
        summary = {"statistic": row["statistic"], "time": {"duration": row["duration"]}}
        (report / gui.SUMMARY_FILENAME).write_text(json.dumps(summary), encoding="utf-8")


class SparseTree:
    """Materialize small metadata and remember exactly which sources were read.

    List the target group first. Only registering a new group requires its
    ancestors and their neighbours.
    """

    def __init__(self, client, bucket: str, prefix: str, public: Path, group: Path,
                 report_name: str, keep: int):
        self.client, self.bucket, self.prefix = client, bucket, prefix
        self.public, self.group = public, group
        self.report_name, self.keep = report_name, keep
        self.listings = {}
        self.metadata_etags = {}
        self.cache_folders = set()
        self.expired = set()
        self.retry_page = None
        self.registered = False
        self.force = {group}

    def key(self, folder: Path, name: str = "") -> str:
        relative = (folder / name).as_posix()
        return self.prefix + (relative if relative != "." else "")

    def read_metadata(self, key: str, limit: int = 2_000_000, *, inline: bool = False) -> bytes | None:
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise
        self.metadata_etags[key] = response["ETag"]
        try:
            if inline:
                return read_inline(response["Body"])
            data = response["Body"].read(limit + 1)
        finally:
            response["Body"].close()
        if len(data) > limit:
            raise ValueError(f"S3 navigation metadata is too large: {key}")
        return data

    def head_entry_page(self, folder: Path) -> dict | None:
        key = self.key(folder, gui.INDEX_FILENAME)
        try:
            response = self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise
        self.metadata_etags[key] = response["ETag"]
        return response

    def group_rows(self, files: dict, folders: set[str]) -> dict:
        page = files.get(gui.INDEX_FILENAME)
        if not page:
            return {}
        key = self.key(self.group, gui.INDEX_FILENAME)
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        with closing(response["Body"]) as stream:
            # check_unchanged re-lists the group, including this ETag.
            if response["ETag"] != page["ETag"]:
                raise RuntimeError("S3 navigation changed while reading the index; refusing to publish")
            html = stream.read() if self.report_name in folders else None
            try:
                data = read_inline(BytesIO(html) if html is not None else stream)
                record = json.loads(data) if data else None
            except ValueError:
                return {}
        if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 1:
            return {}
        rows = record.get("reports")
        if not isinstance(rows, dict):
            return {}
        self.registered = bool(rows.keys() & folders)
        if html is not None and self.report_name in rows:
            # Invalidate just this row before overwriting a snapshot. A failed
            # retry must not leave the old statistics in use for the next job.
            del rows[self.report_name]
            self.retry_page = {"Key": key, "IfMatch": page["ETag"],
                               "Body": html.replace(data, gui.encode_navigation(record).encode(), 1)}
        return {name: row for name, row in rows.items() if valid_row(row)}

    def restore_cached(self, folder: Path) -> bool:
        if folder.name.startswith(gui.JOB_PREFIX) or gui.report_datetime(folder) is not None:
            return False
        key = self.key(folder, gui.INDEX_FILENAME)
        try:
            data = self.read_metadata(key, inline=True)
            if key not in self.metadata_etags:
                # A first upload is visible before registration. Leave the
                # unfinished group out of both the index and legacy repair.
                return object_exists(self.client, self.bucket, self.prefix + GROUP_LOCKS + folder.as_posix())
            if data is not None:
                record = json.loads(data)
        except ValueError:
            # Discover a damaged or oversized page live. Its legacy pointer may be stale.
            return False
        if data is None:
            data = self.read_metadata(self.key(folder, gui.NAVIGATION_METADATA_FILENAME), MAX_NAVIGATION_BYTES)
            if data is None:
                return False
            record = json.loads(data)
        if not isinstance(record, dict) or record.get("version") != 1:
            raise ValueError(f"Unsupported S3 navigation metadata: {folder}")
        local = self.public / folder
        modified = record.get("modified_at", "")
        if not isinstance(modified, str):
            raise ValueError(f"Invalid modification time in S3 navigation metadata: {folder}")
        latest = record.get("latest")
        if latest is not None:
            if (not isinstance(latest, dict) or not isinstance(latest.get("path"), str)
                    or not isinstance(latest.get("modified_at"), str)):
                raise ValueError(f"Invalid latest report in S3 navigation metadata: {folder}")
            path = Path(relative_key(latest["path"]))
            if any(part in gui.HIDDEN_INDEX_ENTRIES for part in path.parts):
                raise ValueError(f"Invalid latest report path in S3 navigation metadata: {folder}")
            # Static parents depend on stable links. The neighbour may
            # replace its redirect and expire the cached job at any time.
            alias = folder / path.parent / gui.LATEST_DIRNAME
            if not self.head_entry_page(alias):
                return False
            self.metadata_etags[key] = None
            self.metadata_etags[self.key(alias, gui.INDEX_FILENAME)] = None
            self.metadata_etags.pop(self.key(folder, gui.NAVIGATION_METADATA_FILENAME), None)
            report = local / path
            (report / "widgets").mkdir(parents=True, exist_ok=True)
            (report / gui.INDEX_FILENAME).touch()
            (report / gui.MODIFIED_AT_FILENAME).write_text(latest["modified_at"], encoding="utf-8")
        local.mkdir(parents=True, exist_ok=True)
        (local / gui.MODIFIED_AT_FILENAME).write_text(modified, encoding="utf-8")
        return True

    def missing_navigation(self) -> list[Path]:
        pages = []
        linked = set(self.force)
        for folder in sorted(self.cache_folders - self.force):
            files, _ = self.listings[folder]
            local = self.public / folder
            if gui.INDEX_FILENAME not in files:
                # A page below an untouched legacy parent may not be linked yet.
                if folder.parent not in linked:
                    continue
                pages.append(gui.index_folder(local, root=self.public, static_parents=True))
                linked.add(folder)
            else:
                gui.generate_latest_alias(local, root=self.public)
            alias = local / gui.LATEST_DIRNAME
            if (alias / gui.INDEX_FILENAME).is_file() and not self.head_entry_page(folder / gui.LATEST_DIRNAME):
                pages.append(alias / gui.INDEX_FILENAME)
        return pages

    def list_folder(self, folder: Path) -> tuple[dict, set[str]]:
        files, folders = directory_listing(self.client, self.bucket, self.key(folder).rstrip("/") + "/")
        if folder == Path():
            files.pop(LOCK_NAME, None)
            folders.discard(LOCK_DIR)
        return files, folders

    def restore_group(self, listing) -> None:
        root = Path(self.prefix.rstrip("/"))
        if gui.job_id(root) is not None or gui.report_datetime(root) is not None:
            raise ValueError("--s3-uri must select a navigation root, not an Allure report")
        self.restore_folder(self.group, listing)
        files, folders = self.listings[self.group]
        if self.registered:
            return
        # Older indexes may have no rows. A folder marker alone is not a redirect.
        if (gui.INDEX_FILENAME in files and gui.LATEST_DIRNAME in folders
                and self.head_entry_page(self.group / gui.LATEST_DIRNAME)):
            self.registered = True

    def validate_parent_paths(self) -> dict:
        indexes = {}
        for folder in self.group.parents:
            files, folders = self.list_folder(folder)
            if gui.INDEX_FILENAME in files and folders & {"widgets", "data"}:
                raise ValueError("--s3-uri and report group must select a navigation root, not an Allure report")
            indexes[folder] = files.get(gui.INDEX_FILENAME, {}).get("ETag")
        return indexes

    def check_parent_indexes(self, previous: dict) -> None:
        for folder, etag in previous.items():
            current = self.listings[folder][0].get(gui.INDEX_FILENAME, {}).get("ETag")
            if current == etag:
                continue
            # A sibling may have registered during generation. Only a Core
            # directory index is an expected replacement.
            data = self.read_metadata(self.key(folder, gui.INDEX_FILENAME), inline=True)
            record = json.loads(data) if data else None
            if not (isinstance(record, dict) and record.get("version") == 1
                    and record.get("reports") == {} and record.get("latest") is None):
                raise RuntimeError("S3 navigation changed during generation; refusing to publish")

    def restore_parents(self) -> None:
        self.force.update(self.group.parents)
        for folder in reversed(self.group.parents):
            if folder not in self.listings:
                self.restore_folder(folder)

    def restore_folder(self, folder: Path, listing=None) -> None:
        local = self.public / folder
        if folder not in self.force and self.restore_cached(folder):
            return
        local.mkdir(parents=True, exist_ok=True)
        if listing is None:
            listing = self.list_folder(folder)
        self.listings[folder] = listing
        files, folders = listing
        scope = Path(self.prefix.rstrip("/")) if folder == Path() else folder
        is_report = (gui.job_id(scope) is not None or gui.report_datetime(scope) is not None
                     or (gui.INDEX_FILENAME in files and bool(folders & {"widgets", "data"})))
        if is_report:
            if folder in self.force:
                raise ValueError("--s3-uri and report group must select a navigation root, not an Allure report")
            (local / "widgets").mkdir(exist_ok=True)
            (local / gui.INDEX_FILENAME).touch()
            summary = self.read_metadata(self.key(folder, gui.SUMMARY_FILENAME))
            if summary is not None:
                (local / gui.SUMMARY_FILENAME).write_bytes(summary)
        else:
            self.cache_folders.add(folder)
            for name in files.keys() - gui.HIDDEN_INDEX_ENTRIES:
                (local / name).touch()

        if gui.MODIFIED_AT_FILENAME in files:
            data = self.read_metadata(self.key(folder, gui.MODIFIED_AT_FILENAME), 64_000)
            if data is not None:
                (local / gui.MODIFIED_AT_FILENAME).write_bytes(data)
        if is_report:
            if not gui.read_modified_at(local) and gui.INDEX_FILENAME in files:
                (local / gui.MODIFIED_AT_FILENAME).write_text(files[gui.INDEX_FILENAME]["LastModified"].isoformat())
            return

        # Only live prefixes can supply names. Cached rows represent completed
        # snapshots. New or uncached jobs still need their entry page checked.
        rows = self.group_rows(files, folders) if folder == self.group else {}
        folders = {name for name in folders
                   if name in rows or not name.startswith("job_") or self.head_entry_page(folder / name)}
        if folder == self.group and self.keep > 0:
            jobs = sorted({name for name in folders if name.startswith("job_")} | {self.report_name},
                          key=lambda name: (retention_id(Path(name)), name))
            self.expired = set(jobs[:-self.keep])
            if self.report_name in self.expired:
                raise ValueError("The new report ID falls outside REPORTS_TO_KEEP; use a newer unique ID")
        for name in sorted(folders - gui.HIDDEN_INDEX_ENTRIES):
            child = folder / name
            if child == self.group:
                continue  # Already restored before walking the parents.
            if folder == self.group and (name in self.expired or name == self.report_name):
                # S3 has already selected its ID window. Only surviving jobs
                # should participate in the local time-based retention check.
                continue
            if name in rows:
                restore_row(local / name, rows[name])
            else:
                self.restore_folder(child)

        # Do not publish empty links for subtrees containing only active
        # first uploads or unfinished snapshots. Only the local stub is removed.
        if (folder not in self.force and not files and listing[1] - gui.HIDDEN_INDEX_ENTRIES
                and not any(local.iterdir())):
            local.rmdir()
            self.cache_folders.remove(folder)
            del self.listings[folder]

    def check_unchanged(self) -> None:
        for folder, before in self.listings.items():
            current = self.list_folder(folder)
            if folder in self.group.parents:
                # A sibling may have begun uploading since the parent LIST.
                for name in current[1] - before[1]:
                    if not object_exists(self.client, self.bucket, self.key(folder / name, gui.INDEX_FILENAME)):
                        current[1].remove(name)
            if listing_version(current) != listing_version(before):
                raise RuntimeError("S3 navigation changed during generation; refusing to publish")
        for key, etag in self.metadata_etags.items():
            condition = {"IfMatch": etag} if etag is not None else {}
            self.client.head_object(Bucket=self.bucket, Key=key, **condition)
