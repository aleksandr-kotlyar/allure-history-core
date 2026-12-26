"""Read the navigation metadata needed by an incremental S3 publisher."""

from __future__ import annotations

from contextlib import closing
from io import BytesIO
import json
from pathlib import Path

from report_paths import DATED_REPORT, select_report_name

from botocore.exceptions import ClientError

import generate_index as gui
from generate_index import read_inline


LOCK_NAME = ".allure-history-index.lock"
LOCK_DIR = ".allure-history-locks"
GROUP_LOCKS = LOCK_DIR + "/groups/"
MAX_SUMMARY_BYTES = 2_000_000
MAX_NAVIGATION_BYTES = gui.MAX_NAVIGATION_BYTES
MAX_TIMESTAMP_BYTES = 64_000


class IndexChanged(RuntimeError):
    """An index changed without accompanying navigation metadata."""


def head_if_present(client, bucket, key):
    try:
        return client.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise


def relative_key(key: str) -> str:
    parts = key.split("/")
    if (not key or any(part in {"", ".", ".."} for part in parts)
            or "\\" in key or any(ord(char) < 32 for char in key)):
        raise ValueError(f"Unsafe relative object key: {key!r}")
    return key


def inventory(client, bucket: str, prefix: str, *, include_markers: bool = False, root=False) -> dict:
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


def directory_listing(client, bucket: str, prefix: str, *, raw=False, root=False) -> tuple[dict, set[str]]:
    """List one level; S3 collapses report assets into CommonPrefixes."""
    files, folders = {}, set()
    pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix, Delimiter="/")
    for page in pages:
        for item in page.get("Contents", []):
            key = item["Key"][len(prefix):]
            if raw and not key:
                files[key] = item
            elif key and not key.endswith("/") and not (root and key == LOCK_NAME):
                files[relative_key(key)] = item
        for item in page.get("CommonPrefixes", []):
            key = relative_key(item["Prefix"][len(prefix):].removesuffix("/"))
            if "/" in key:
                raise ValueError(f"Expected one directory level: {key!r}")
            folders.add(key)
    if root:
        folders.discard(LOCK_DIR)
    return files, folders


def listing_version(listing: tuple[dict, set[str]]) -> tuple:
    files, folders = listing
    return sorted((key, item["ETag"]) for key, item in files.items()), sorted(folders)


def valid_row(row: object) -> bool:
    return (valid_summary(row) and isinstance(row.get("modified_at"), str)
            and gui.parse_modified_at(row["modified_at"]) is not None)


def valid_summary(row: object) -> bool:
    if (not isinstance(row, dict) or not isinstance(row.get("report_id", ""), str)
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
    marker = row["modified_at"] if isinstance(row.get("modified_at"), str) else ""
    if row.get("report_id"):
        marker += "\nreport_id=" + row["report_id"]
    (report / gui.MODIFIED_AT_FILENAME).write_text(marker, encoding="utf-8")
    if row["statistic"] is not None:
        summary = {"statistic": row["statistic"], "time": {"duration": row["duration"]}}
        (report / gui.SUMMARY_FILENAME).write_text(json.dumps(summary), encoding="utf-8")


class SparseTree:
    """Materialize small metadata and remember exactly which sources were read.

    Only new groups and migrations require parent listings. Other subtrees
    need only their cached latest-report pointer. Legacy subtrees are discovered
    once with delimiter listings, without reading report HTML or attachments.
    """

    def __init__(self, client, bucket: str, prefix: str, public: Path, group: Path,
                 report_name: str):
        self.client, self.bucket, self.prefix = client, bucket, prefix
        self.public, self.group = public, group
        self.report_name = report_name
        self.listings = {}
        self.metadata_etags = {}
        self.navigation_bytes = {}
        self.rows = {}
        self.retained = {}
        self.page_headers = {}
        self.defaults = {}
        self.cache_folders = set()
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

    def has_entry_page(self, folder: Path) -> bool:
        key = self.key(folder, gui.INDEX_FILENAME)
        entry = head_if_present(self.client, self.bucket, key)
        if entry is None:
            return False
        self.metadata_etags[key] = entry["ETag"]
        return True

    def restore_cached(self, folder: Path) -> bool:
        if folder.name.startswith(gui.JOB_PREFIX) or gui.report_datetime(folder) is not None:
            return False
        key = self.key(folder, gui.INDEX_FILENAME)
        try:
            data = self.read_metadata(key, inline=True)
            if key not in self.metadata_etags:
                # A sibling may have staged files but not yet committed its first report.
                if head_if_present(self.client, self.bucket, self.prefix + GROUP_LOCKS + folder.as_posix()):
                    local = self.public / folder
                    local.rmdir()
                    return True
                return False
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
        if not isinstance(record.get("modified_at", ""), str):
            raise ValueError(f"Invalid modification time in S3 navigation metadata: {folder}")
        if record.get("default_namespace") and self.has_entry_page(folder / gui.LATEST_DIRNAME):
            (local / gui.LATEST_DIRNAME).mkdir(exist_ok=True)
            (local / gui.LATEST_DIRNAME / gui.INDEX_FILENAME).touch()
        latest = record.get("latest")
        if latest is not None:
            if (not isinstance(latest, dict) or not isinstance(latest.get("path"), str)
                    or not isinstance(latest.get("modified_at", ""), str)):
                raise ValueError(f"Invalid latest report in S3 navigation metadata: {folder}")
            path = Path(relative_key(latest["path"]))
            if any(part in gui.HIDDEN_INDEX_ENTRIES for part in path.parts):
                raise ValueError(f"Invalid latest report path in S3 navigation metadata: {folder}")
            if path.name.startswith("job_") and not self.has_entry_page(folder / path):
                return False
            if not self.has_entry_page(folder / path.parent / gui.LATEST_DIRNAME):
                return False
            # A cached sibling only needs an entry page for its stable latest/ link.
            report = local / path
            (report / "widgets").mkdir(parents=True, exist_ok=True)
            (report / gui.INDEX_FILENAME).touch()
        return True

    def missing_navigation(self) -> list[Path]:
        pages = []
        linked = set(self.force)
        for folder in sorted(self.cache_folders - self.force):
            files, _ = self.listings[folder]
            local = self.public / folder
            if gui.INDEX_FILENAME not in files:
                if folder.parent not in linked:
                    continue
                pages.append(gui.index_folder(local, root=self.public))
                linked.add(folder)
            else:
                latest = min((p for p in gui.iter_entries(local) if gui.is_report_folder(p)),
                             key=gui.entry_sort_key, default=None)
                gui.generate_latest_alias(local, latest, root=self.public)
            alias = local / gui.LATEST_DIRNAME
            if (alias / gui.INDEX_FILENAME).is_file() and not self.has_entry_page(folder / gui.LATEST_DIRNAME):
                pages.append(alias / gui.INDEX_FILENAME)
        return pages

    def list_folder(self, folder: Path):
        listing = directory_listing(self.client, self.bucket, self.key(folder).rstrip("/") + "/", root=not folder.parts)
        self.listings[folder] = listing
        files, folders = listing
        scope = Path(self.prefix.rstrip("/")) if folder == Path() else folder
        is_report = ((gui.report_name(scope) and not any(gui.report_name(Path(p)) for p in folders))
                     or (gui.INDEX_FILENAME in files and bool(folders & {"widgets", "data"})))
        if is_report and folder in self.force:
            raise ValueError("--s3-uri and report group must select a navigation root, not an Allure report")
        return files, folders, is_report

    def read_rows(self, folder: Path) -> dict:
        page = self.listings[folder][0].get(gui.INDEX_FILENAME)
        if not page:
            return {}
        key = self.key(folder, gui.INDEX_FILENAME)
        version = key, page["ETag"]
        if version not in self.navigation_bytes:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            with closing(response["Body"]) as stream:
                if response["ETag"] != page["ETag"]:
                    raise IndexChanged(f"S3 navigation changed while reading the index: {key}")
                self.navigation_bytes[version] = stream.read()
                self.page_headers[version] = response
        if version not in self.rows:
            self.rows[version] = self.parse_rows(folder, self.navigation_bytes[version])
        return self.rows[version]

    def parse_rows(self, folder, page):
        try:
            data = read_inline(BytesIO(page))
            record = json.loads(data) if data else None
        except ValueError:
            return {}
        if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 1:
            return {}
        if record.get("default_namespace"):
            self.defaults[folder] = gui.default_namespace(record["default_namespace"])
        rows = record.get("reports")
        if not isinstance(rows, dict):
            return {}
        return {name: row for name, row in rows.items() if valid_row(row)
                and ("report_id" in row or not DATED_REPORT.fullmatch(name))}

    def select_snapshot(self, report_id, fmt, sha):
        files, folders = self.listings[self.group]
        rows = self.read_rows(self.group)

        def previous_id(name):
            if name in rows:
                return rows[name]["report_id"]
            path = self.group / name
            if name not in folders or not self.has_entry_page(path):
                return None
            raw = self.read_metadata(self.key(path, gui.MODIFIED_AT_FILENAME), MAX_TIMESTAMP_BYTES)
            return gui.report_id_from_marker((raw or b"").decode())

        self.report_name = select_report_name(report_id, fmt, sha, folders | files.keys(), previous_id)
        return self.report_name

    def visible_entries(self, folder: Path) -> dict:
        """Use only names from S3. Uncached job prefixes need a completion check."""
        _, folders = self.listings[folder]
        rows = self.read_rows(folder)
        entries = {}
        for name in folders - gui.HIDDEN_INDEX_ENTRIES:
            # Publication inventories its own target and renders the generated row.
            if folder == self.group and name == self.report_name:
                continue
            if folder / name in self.force:
                entries[name] = None
            elif (name in rows or not (name.startswith("job_") or DATED_REPORT.fullmatch(name))
                  or self.has_entry_page(folder / name)):
                entries[name] = rows.get(name)
        return entries

    def preflight(self) -> bool:
        """Reuse a complete, locked namespace index. Otherwise prepare live discovery."""
        files, folders = self.listings[self.group]
        rows = self.read_rows(self.group)
        if (rows and rows.keys() == folders - gui.HIDDEN_INDEX_ENTRIES
                and not files.keys() - gui.HIDDEN_INDEX_ENTRIES
                and all(gui.report_name(Path(name)) for name in rows)):
            self.retained = {name: row for name, row in rows.items() if name != self.report_name}
            return True

        # Dated reports missing from the index were already checked during selection.
        if self.report_name in folders and self.report_name not in rows and self.report_name.startswith(gui.JOB_PREFIX):
            self.has_entry_page(self.group / self.report_name)
        if not rows and not (
                gui.INDEX_FILENAME in files and gui.LATEST_DIRNAME in folders
                and self.has_entry_page(self.group / gui.LATEST_DIRNAME)):
            # An existing legacy page and its redirect also prove registration.
            for parent in self.group.parents:
                self.force.add(parent)
                self.list_folder(parent)
        for name, row in self.visible_entries(self.group).items():
            if row is not None or not name.startswith("job_"):
                continue
            folder = self.group / name
            files, _, is_report = self.list_folder(folder)
            # For retained jobs the listing now guards both entry and timestamp.
            entry = self.key(folder, gui.INDEX_FILENAME)
            if self.metadata_etags.pop(entry) != files.get(gui.INDEX_FILENAME, {}).get("ETag"):
                raise RuntimeError(f"S3 report changed during selection: {entry}")
            if files.get(gui.MODIFIED_AT_FILENAME, {}).get("Size", 0) > MAX_TIMESTAMP_BYTES:
                raise ValueError(f"S3 navigation metadata is too large: {folder}")
            if is_report:
                key = self.key(folder, gui.SUMMARY_FILENAME)
                summary = head_if_present(self.client, self.bucket, key)
                if summary:
                    if summary.get("ContentLength", summary.get("Size", 0)) > MAX_SUMMARY_BYTES:
                        raise ValueError(f"S3 navigation metadata is too large: {key}")
                    self.metadata_etags[key] = summary["ETag"]
        return False

    def check_index(self, folder: Path, before: dict, current: dict) -> None:
        page = current.get(gui.INDEX_FILENAME)
        if before.get(gui.INDEX_FILENAME, {}).get("ETag") == (page or {}).get("ETag"):
            return
        if folder in self.group.parents and not current:
            # Cleanup may retire an empty parent while a new sibling is being
            # generated. Registration rebuilds it under the structural lock.
            return
        if page:
            key = self.key(folder, gui.INDEX_FILENAME)
            try:
                raw = self.read_metadata(key, inline=True)
                if raw and json.loads(raw).get("version") == 1:
                    return
            except (ValueError, AttributeError):
                pass
        if (page and gui.INDEX_FILENAME not in before and gui.NAVIGATION_METADATA_FILENAME not in before
                and gui.NAVIGATION_METADATA_FILENAME in current):
            return
        raise IndexChanged(f"Unmanaged S3 navigation changed at index: {self.key(folder, gui.INDEX_FILENAME)}")

    def restore(self) -> None:
        before = self.listings
        self.listings = {}
        self.restore_folder(Path() if Path() in self.force else self.group)
        # Missing groups still need live listings and metadata for their parents.
        for folder in sorted(self.force, key=lambda value: len(value.parts)):
            if folder not in self.listings:
                self.restore_folder(folder)
            if folder in before:
                self.check_index(folder, before[folder][0], self.listings[folder][0])

    def restore_folder(self, folder: Path) -> None:
        local = self.public / folder
        local.mkdir(parents=True, exist_ok=True)
        if (folder not in self.force and gui.job_id(folder) is None
                and not gui.report_datetime(folder) and self.restore_cached(folder)):
            return
        files, _, is_report = self.list_folder(folder)
        if is_report:
            (local / "widgets").mkdir(exist_ok=True)
            (local / gui.INDEX_FILENAME).touch()
            summary = self.read_metadata(self.key(folder, gui.SUMMARY_FILENAME), MAX_SUMMARY_BYTES)
            if summary is not None:
                (local / gui.SUMMARY_FILENAME).write_bytes(summary)
            if gui.MODIFIED_AT_FILENAME in files:
                data = self.read_metadata(self.key(folder, gui.MODIFIED_AT_FILENAME), MAX_TIMESTAMP_BYTES)
                if data is not None:
                    (local / gui.MODIFIED_AT_FILENAME).write_bytes(data)
            if not gui.read_modified_at(local) and gui.INDEX_FILENAME in files:
                (local / gui.MODIFIED_AT_FILENAME).write_text(files[gui.INDEX_FILENAME]["LastModified"].isoformat())
            return

        self.cache_folders.add(folder)
        for name in files.keys() - gui.HIDDEN_INDEX_ENTRIES:
            (local / name).touch()

        # Prefixes appear as soon as the first asset lands. The entry page
        # is uploaded last and marks completion of a new snapshot.
        for name, row in sorted(self.visible_entries(folder).items()):
            if row is None:
                self.restore_folder(folder / name)
            elif folder == self.group:
                if name in files:
                    raise ValueError(f"Conflicting S3 file and report prefix at {folder / name}")
                self.retained[name] = row
            else:
                restore_row(local / name, row)

        # A first upload can expose both assets and trends before its entry
        # page. Drop empty ancestors too, but keep established history groups.
        original = self.listings[folder][1]
        if (folder not in self.force and not files and ".history" not in original
                and original != {"history"} and not any(local.iterdir())):
            local.rmdir()
            self.cache_folders.remove(folder)

    def check_unchanged(self) -> None:
        for folder, before in self.listings.items():
            current = directory_listing(self.client, self.bucket, self.key(folder).rstrip("/") + "/", root=not folder.parts)
            if folder in self.force:
                files, folders = current
                self.check_index(folder, before[0], files)
                self.listings[folder] = current
                if folder == self.group and any(name.startswith("job_") or DATED_REPORT.fullmatch(name)
                                                for name in folders ^ before[1]):
                    raise RuntimeError("S3 report set changed during generation")
                continue
            if listing_version(current) != listing_version(before):
                raise RuntimeError("S3 report changed during generation; refusing to publish")
        for key, etag in self.metadata_etags.items():
            self.client.head_object(Bucket=self.bucket, Key=key, IfMatch=etag)
