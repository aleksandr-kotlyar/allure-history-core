from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from report_paths import DATED_REPORT, report_group_path


INDEX_FILENAME = "index.html"
JOB_PREFIX = "job_"
MODIFIED_AT_FILENAME = ".modified_at"
SUMMARY_FILENAME = "widgets/summary.json"
MAX_NAVIGATION_BYTES = 32_000_000
NAVIGATION_TAG = '<script id="allure-navigation" type="application/json">'
NAVIGATION_METADATA_FILENAME = ".allure-history-navigation.json"
HISTORY_DIRNAME = "history"
LATEST_DIRNAME = "latest"
HIDDEN_INDEX_ENTRIES = {INDEX_FILENAME, MODIFIED_AT_FILENAME, HISTORY_DIRNAME, LATEST_DIRNAME,
                        ".history", NAVIGATION_METADATA_FILENAME}

ROOT_INDEX_DIR = "public"
PUBLIC_TITLE = os.environ.get("ALLURE_HISTORY_PUBLIC_TITLE", "allure-history")
PUBLISHER_TITLE = os.environ.get(
    "ALLURE_HISTORY_PUBLISHER_TITLE",
    "Allure History Publisher",
)
PAGES_NAME = os.environ.get("ALLURE_HISTORY_PAGES_NAME", "static Pages")
DESKTOP_LIST_BATCH_SIZE_ENV = "ALLURE_HISTORY_INDEX_DESKTOP_BATCH_SIZE"
MOBILE_LIST_BATCH_SIZE_ENV = "ALLURE_HISTORY_INDEX_MOBILE_BATCH_SIZE"
DESKTOP_LIST_BATCH_SIZE = 25
MOBILE_LIST_BATCH_SIZE = 12
SHOW_FOOTER_ENV = "ALLURE_HISTORY_SHOW_FOOTER"
SHOW_INTRO_ENV = "ALLURE_HISTORY_SHOW_INTRO"
VERSION_ENV = "ALLURE_HISTORY_VERSION"
VERSION_URL_ENV = "ALLURE_HISTORY_VERSION_URL"
GENERATOR_NAME = os.environ.get("ALLURE_HISTORY_GENERATOR_NAME", "allure-history-core")
GENERATOR_URL = os.environ.get(
    "ALLURE_HISTORY_GENERATOR_URL",
    "https://gitlab.com/aleksandr-kotlyar/allure-history-core",
)
MOVING_REF_VERSIONS = {"latest", "master", "main"}

STYLE = """
        :root {
            color-scheme: light dark;
            --bg: #f6f8fa;
            --panel: #ffffff;
            --text: #24292f;
            --muted: #57606a;
            --border: #d0d7de;
            --row: #f6f8fa;
            --link: #0969da;
            --latest-bg: #d9f1ff;
            --latest-border: #a6ddff;
            --latest-text: #075985;
            --allure-passed: #97cc64;
            --allure-failed: #fd5a3e;
            --allure-broken: #ffd050;
            --allure-skipped: #aaaaaa;
            --allure-unknown: #d35ebe;
        }

        :root[data-theme="dark"] {
            color-scheme: dark;
            --bg: #0d1117;
            --panel: #161b22;
            --text: #e6edf3;
            --muted: #8b949e;
            --border: #30363d;
            --row: #21262d;
            --link: #58a6ff;
            --latest-bg: #102a3a;
            --latest-border: #1f5f7a;
            --latest-text: #8bd7ff;
        }

        :root[data-theme="dark"] .summary-compact.issue {
            color: #e5534b;
        }

        :root[data-theme="dark"] .summary-compact.passed {
            color: #3fb950;
        }

        :root[data-theme="dark"] .summary-compact.skipped {
            color: #aaaaaa;
        }

        :root[data-theme="light"] {
            color-scheme: light;
        }

        * {
            box-sizing: border-box;
        }

        body {
            margin: 0;
            background: var(--bg);
            color: var(--text);
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
            line-height: 1.5;
        }

        main {
            width: min(960px, calc(100% - 32px));
            margin: 32px auto;
        }

        .page-header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 12px;
            position: sticky;
            top: 0;
            z-index: 2;
            margin: -8px 0 12px;
            padding: 8px 0 12px;
            background: var(--bg);
        }

        h1 {
            margin: 0;
            font-size: 24px;
            font-weight: 650;
            overflow-wrap: anywhere;
        }

        .hero {
            margin: 0 0 24px;
            padding: 16px 20px;
            border: 1px solid var(--border);
            border-radius: 12px;
            background: var(--panel);
        }

        .hero h2 {
            margin: 0 0 6px;
            font-size: 1.35rem;
            line-height: 1.2;
        }

        .hero p {
            max-width: 760px;
            margin: 0;
            color: #4a5568;
            line-height: 1.5;
        }

        :root[data-theme="dark"] .hero p {
            color: #adbac7;
        }

        .breadcrumbs {
            display: flex;
            flex-wrap: wrap;
            align-items: baseline;
            min-width: 0;
        }

        .breadcrumb-separator {
            margin: 0 4px;
            color: var(--muted);
            font-weight: 500;
        }

        .theme-toggle {
            min-width: 68px;
            min-height: 32px;
            flex: 0 0 auto;
            border: 1px solid var(--border);
            border-radius: 6px;
            background: var(--panel);
            color: var(--muted);
            cursor: pointer;
            font: inherit;
            font-size: 12px;
            font-weight: 500;
            transition: background-color 120ms ease, border-color 120ms ease, box-shadow 120ms ease;
        }

        .theme-toggle:hover,
        .theme-toggle:focus-visible {
            border-color: var(--link);
            box-shadow: 0 0 0 3px color-mix(in srgb, var(--link) 22%, transparent);
        }

        .theme-toggle:hover {
            background: color-mix(in srgb, var(--link) 10%, var(--panel));
        }

        .theme-toggle:focus-visible {
            outline: none;
        }

        table {
            width: 100%;
            overflow: hidden;
            border: 1px solid var(--border);
            border-radius: 8px;
            border-spacing: 0;
            background: var(--panel);
            box-shadow: 0 1px 2px rgba(27, 31, 36, 0.04);
        }

        th,
        td {
            padding: 10px 14px;
            border-bottom: 1px solid var(--border);
            text-align: left;
            vertical-align: middle;
        }

        th {
            background: var(--row);
            color: var(--muted);
            font-size: 12px;
            font-weight: 600;
            text-transform: uppercase;
        }

        tr:last-child td {
            border-bottom: 0;
        }

        tr:hover td {
            background: var(--row);
        }

        [hidden] {
            display: none !important;
        }

        .name-cell,
        .latest-report-cell {
            width: auto;
        }

        .history-cell {
            width: 86px;
            text-align: center;
            white-space: nowrap;
        }

        .result-cell {
            width: 220px;
            white-space: nowrap;
        }

        .duration-cell {
            width: 110px;
            white-space: nowrap;
        }

        .entry-title {
            display: flex;
            min-width: 0;
            align-items: baseline;
            gap: 6px;
            line-height: 1.4;
        }

        .entry-link {
            min-width: 0;
            overflow-wrap: anywhere;
        }

        .latest-badge {
            display: inline-flex;
            min-height: 20px;
            flex: 0 0 auto;
            align-items: center;
            border: 1px solid var(--latest-border);
            border-radius: 999px;
            padding: 1px 8px 2px;
            background: var(--latest-bg);
            color: var(--latest-text);
            font-size: 11px;
            font-weight: 700;
            line-height: 1.3;
            text-transform: lowercase;
        }

        .history-link {
            display: inline-flex;
            width: 32px;
            height: 32px;
            align-items: center;
            justify-content: center;
            border-radius: 6px;
            color: var(--link);
            vertical-align: middle;
        }

        .history-link:hover {
            background: color-mix(in srgb, var(--link) 10%, transparent);
            text-decoration: none;
        }

        .history-link:focus-visible {
            outline: 2px solid var(--link);
            outline-offset: 2px;
        }

        .history-icon {
            width: 18px;
            height: 18px;
            fill: none;
            stroke: currentColor;
            stroke-linecap: round;
            stroke-linejoin: round;
            stroke-width: 2;
        }

        .modified-cell {
            width: 190px;
            color: var(--muted);
            font-variant-numeric: tabular-nums;
            text-align: right;
            white-space: nowrap;
        }

        .directory-index .modified-cell {
            width: 220px;
        }

        .result-cell,
        .duration-cell {
            color: var(--muted);
            font-variant-numeric: tabular-nums;
            white-space: nowrap;
        }

        .summary-compact {
            display: inline-block;
            padding: 1px 8px;
            font-size: 12px;
            line-height: 1.5;
            white-space: nowrap;
        }

        .result-cell a,
        .duration-cell a {
            color: inherit;
            text-decoration: none;
        }

        .summary-compact.issue {
            color: #d93025;
            font-weight: 600;
            text-decoration: underline;
            text-decoration-style: dotted;
            text-underline-offset: 3px;
        }

        .summary-compact.passed {
            color: #2f9e44;
            font-weight: 500;
        }

        .summary-compact.skipped {
            color: #aaaaaa;
            font-weight: 500;
        }

        a {
            color: var(--link);
            text-decoration: none;
        }

        a:hover {
            text-decoration: underline;
        }

        .list-controls {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 12px;
            margin-top: 12px;
            color: var(--muted);
            font-size: 13px;
        }

        .show-more {
            min-width: 104px;
            min-height: 34px;
            flex: 0 0 auto;
            border: 1px solid var(--border);
            border-radius: 6px;
            background: var(--panel);
            color: var(--text);
            cursor: pointer;
            font: inherit;
            font-size: 13px;
            font-weight: 600;
        }

        .show-more:hover {
            background: var(--row);
        }

        .show-more:focus-visible {
            outline: 2px solid var(--link);
            outline-offset: 2px;
        }

        @media (max-width: 640px) {
            main {
                width: min(100% - 20px, 960px);
                margin: 16px auto;
            }

            h1 {
                font-size: 20px;
            }

            .page-header {
                align-items: flex-start;
                flex-direction: column;
            }

            .theme-toggle {
                min-width: 64px;
                min-height: 30px;
            }

            .hero {
                padding: 14px 16px;
            }

            .hero h2 {
                margin-bottom: 6px;
                font-size: 1.12rem;
                font-weight: 650;
                line-height: 1.25;
            }

            .hero p {
                font-size: 0.88rem;
                font-weight: 400;
                line-height: 1.45;
            }

            th {
                display: none;
            }

            td {
                display: block;
                border-bottom: 0;
            }

            tr {
                display: block;
                border-bottom: 1px solid var(--border);
            }

            tr:last-child {
                border-bottom: 0;
            }

            .name-cell,
            .latest-report-cell {
                width: 100%;
                padding-bottom: 2px;
            }

            .history-cell {
                width: 100%;
                padding-top: 0;
                padding-bottom: 2px;
                text-align: left;
            }

            .entry-meta,
            .entry-meta-label,
            .entry-meta-link {
                color: var(--muted);
                font-size: 0.82rem;
                font-weight: 500;
                line-height: 1.35;
            }

            .modified-cell {
                padding-top: 0;
                color: var(--muted);
                font-size: 12px;
                font-weight: 400;
                line-height: 1.3;
                font-variant-numeric: tabular-nums;
                text-align: left;
            }

            td[data-label] {
                display: flex;
                align-items: baseline;
                justify-content: space-between;
                column-gap: 8px;
                color: var(--muted);
                font-size: 0.82rem;
                font-weight: 500;
                line-height: 1.35;
            }

            td[data-label]::before {
                content: attr(data-label);
                flex: 0 0 auto;
                color: inherit;
                font: inherit;
                letter-spacing: 0;
                text-transform: none;
            }

            .modified-cell[data-label]::before {
                content: attr(data-label) ":";
                color: var(--muted);
                font-size: 10px;
                font-weight: 400;
                letter-spacing: normal;
                margin-right: 4px;
                opacity: 0.65;
                text-transform: none;
            }

            .modified-cell[data-label] {
                display: block;
            }

            .list-controls {
                align-items: stretch;
                flex-direction: column;
            }

            .show-more {
                width: 100%;
            }
        }

        .generator-footer {
            margin-top: 24px;
            padding: 8px 0;
            color: var(--muted);
            font-size: 12px;
            text-align: center;
        }

        .generator-footer-content {
            display: inline-flex;
            align-items: baseline;
            gap: 4px;
            line-height: 1.5;
        }

        .generator-footer a {
            color: var(--muted);
            text-decoration: underline;
            text-decoration-thickness: 1px;
            text-underline-offset: 3px;
        }

        .generator-footer a:hover {
            color: var(--link);
        }

        .generator-footer .dot-separator {
            line-height: inherit;
        }

        @media (prefers-color-scheme: dark) {
            :root:not([data-theme]) {
                --bg: #0d1117;
                --panel: #161b22;
                --text: #e6edf3;
                --muted: #8b949e;
                --border: #30363d;
                --row: #21262d;
                --link: #58a6ff;
            }

            :root:not([data-theme]) .summary-compact.issue {
                color: #e5534b;
            }

            :root:not([data-theme]) .summary-compact.passed {
                color: #3fb950;
            }
        }
"""

THEME_INIT_SCRIPT = """
        (function () {
            var storedTheme = null;
            try {
                storedTheme = localStorage.getItem("gah-index-theme");
            } catch (error) {
                storedTheme = null;
            }

            var prefersDark = window.matchMedia &&
                window.matchMedia("(prefers-color-scheme: dark)").matches;
            var theme = storedTheme || (prefersDark ? "dark" : "light");

            document.documentElement.dataset.theme = theme;
        })();
"""

THEME_TOGGLE_SCRIPT = """
        (function () {
            var storageKey = "gah-index-theme";
            var button = document.querySelector(".theme-toggle");

            function setTheme(theme, persist) {
                document.documentElement.dataset.theme = theme;

                if (persist) {
                    try {
                        localStorage.setItem(storageKey, theme);
                    } catch (error) {
                        // Continue with the in-page theme even when storage is blocked.
                    }
                }

                button.textContent = theme === "dark" ? "Light" : "Dark";
            }

            setTheme(document.documentElement.dataset.theme || "light", false);

            button.addEventListener("click", function () {
                var currentTheme = document.documentElement.dataset.theme;
                setTheme(currentTheme === "dark" ? "light" : "dark", true);
            });
        })();
"""

LIST_REVEAL_SCRIPT_TEMPLATE = """
        (function () {
            var table = document.querySelector("[data-progressive-list]");

            if (!table) {
                return;
            }

            var rows = Array.prototype.slice.call(
                table.querySelectorAll("tbody tr[data-list-row]")
            );
            var controls = document.querySelector(".list-controls");
            var button = document.querySelector(".show-more");
            var count = document.querySelector(".list-count");

            if (!rows.length || !controls || !button || !count) {
                return;
            }

            var media = window.matchMedia("(max-width: 640px)");
            var visibleRows = 0;

            function batchSize() {
                return media.matches ? __MOBILE_BATCH_SIZE__ : __DESKTOP_BATCH_SIZE__;
            }

            function updateRows(nextVisibleRows) {
                var currentBatchSize = batchSize();
                visibleRows = currentBatchSize <= 0 ?
                    rows.length :
                    Math.min(nextVisibleRows, rows.length);

                rows.forEach(function (row, index) {
                    row.hidden = index >= visibleRows;
                });

                count.textContent = "Showing " + visibleRows + " of " + rows.length;
                controls.hidden = currentBatchSize <= 0 || rows.length <= currentBatchSize;
                button.hidden = currentBatchSize <= 0 || visibleRows >= rows.length;
            }

            button.addEventListener("click", function () {
                updateRows(visibleRows + batchSize());
            });

            function fitViewportBatch() {
                updateRows(Math.max(visibleRows, batchSize()));
            }

            updateRows(batchSize());

            if (media.addEventListener) {
                media.addEventListener("change", fitViewportBatch);
            } else if (media.addListener) {
                media.addListener(fitViewportBatch);
            }
        })();
"""


@dataclass(frozen=True)
class SummaryCount:
    status: str
    count: int


@dataclass(frozen=True)
class ReportSummary:
    status: str
    counts: tuple[SummaryCount, ...]
    total: int
    duration_ms: float | None


def configured_list_batch_size(env_name: str, default: int) -> int:
    raw_value = os.environ.get(env_name)

    if raw_value is None:
        return default

    try:
        return int(raw_value.strip())
    except ValueError:
        return default


def configured_list_batch_sizes() -> tuple[int, int]:
    return (
        configured_list_batch_size(DESKTOP_LIST_BATCH_SIZE_ENV, DESKTOP_LIST_BATCH_SIZE),
        configured_list_batch_size(MOBILE_LIST_BATCH_SIZE_ENV, MOBILE_LIST_BATCH_SIZE),
    )


def list_reveal_script(desktop_batch_size: int, mobile_batch_size: int) -> str:
    return LIST_REVEAL_SCRIPT_TEMPLATE.replace(
        "__DESKTOP_BATCH_SIZE__", str(desktop_batch_size)
    ).replace(
        "__MOBILE_BATCH_SIZE__", str(mobile_batch_size)
    )


def job_id(entry: Path) -> int | None:
    if not entry.name.startswith(JOB_PREFIX):
        return None

    try:
        return int(entry.name.removeprefix(JOB_PREFIX))
    except ValueError:
        return None


def report_datetime(entry: Path) -> datetime | None:
    try:
        match = DATED_REPORT.fullmatch(entry.name)
        return datetime.strptime(match[1], "%Y-%m-%d_%H-%M-%S") if match else None
    except ValueError:
        return None


def report_id_from_marker(marker: str) -> str:
    lines = marker.splitlines()
    return lines[1][10:] if len(lines) > 1 and lines[1].startswith("report_id=") else ""


def dated_report_id(report: Path) -> str:
    marker = report / MODIFIED_AT_FILENAME
    if not DATED_REPORT.fullmatch(report.name) or marker.is_symlink():
        return ""
    if marker.is_file():
        value = report_id_from_marker(marker.read_text(encoding="utf-8"))
        if value:
            return value
    value = indexed_row(report).get("report_id")
    return value if isinstance(value, str) else ""


def read_inline(stream) -> bytes | None:
    # The marker precedes all variable content. Stop before buffering a large table.
    _, marker, start = stream.read(512).partition(NAVIGATION_TAG.encode())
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


@lru_cache(maxsize=1)
def indexed_navigation(page: Path, mtime_ns: int) -> dict:
    # Old Pages archives can have dates in the index but no per-report marker.
    with page.open("rb") as stream:
        raw = read_inline(stream)
    record = json.loads(raw) if raw else None
    if isinstance(record, dict) and record.get("version") == 1 and isinstance(record.get("reports"), dict):
        return record
    return {}


def saved_navigation(folder: Path) -> dict:
    page = folder / INDEX_FILENAME
    if not page.is_symlink():
        try:
            return indexed_navigation(page, page.stat().st_mtime_ns)
        except (OSError, ValueError):
            pass
    return {}


def indexed_row(entry: Path) -> dict:
    if report_name(entry):
        row = saved_navigation(entry.parent).get("reports", {}).get(entry.name)
        if isinstance(row, dict):
            return row
    return {}


def read_modified_at(entry: Path) -> str:
    modified_at_path = entry / MODIFIED_AT_FILENAME
    if modified_at_path.is_symlink():
        return ""
    if not modified_at_path.is_file():
        date = indexed_row(entry).get("modified_at")
        if isinstance(date, str) and parse_modified_at(date):
            return date
        stamp = report_datetime(entry)
        if stamp is not None:
            return stamp.isoformat()
        try:
            summary = json.loads((entry / SUMMARY_FILENAME).read_text(encoding="utf-8"))
            start = numeric_value(summary["time"]["start"])
            if start is not None:
                return datetime.fromtimestamp(start / 1000, UTC).isoformat()
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            pass
        return ""

    lines = modified_at_path.read_text(encoding="utf-8").splitlines()
    if not lines:
        return ""

    return lines[0].strip()


def parse_modified_at(modified_at: str) -> datetime | None:
    if not modified_at:
        return None

    try:
        return datetime.fromisoformat(modified_at.replace("Z", "+00:00"))
    except ValueError:
        return None


def format_datetime(value: datetime) -> str:
    return value.strftime("%d-%b-%Y %H:%M")


def format_entry_modified_at(entry: Path, modified_at: str) -> str:
    if not modified_at and entry.is_dir():
        report = latest_report_for(entry)
        if report is not None:
            modified_at = read_modified_at(report)
        if not modified_at:
            return "n/a"
    parsed_modified_at = parse_modified_at(modified_at)

    if parsed_modified_at is not None:
        return format_datetime(parsed_modified_at)

    if modified_at:
        return modified_at

    return format_datetime(datetime.fromtimestamp(entry.stat().st_mtime))


def numeric_value(value: object) -> float | None:
    if isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        try:
            return float(value) if math.isfinite(value) else None
        except OverflowError:
            return None

    if isinstance(value, str):
        try:
            parsed = float(value.strip())
            return parsed if math.isfinite(parsed) else None
        except ValueError:
            return None

    return None


def integer_value(value: object) -> int:
    parsed_value = numeric_value(value)

    if parsed_value is None or parsed_value < 0:
        return 0

    return int(parsed_value)


def format_duration(duration_ms: object) -> str:
    parsed_duration = numeric_value(duration_ms)

    if parsed_duration is None or parsed_duration < 0:
        return "n/a"

    total_seconds = int(round(parsed_duration / 1000))

    if total_seconds < 1:
        return f"{int(parsed_duration)} ms"

    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    if hours:
        return f"{hours}h {minutes:02d}m {seconds:02d}s"

    if minutes:
        return f"{minutes}m {seconds:02d}s"

    return f"{seconds}s"


SUMMARY_STATUSES = ("failed", "broken", "skipped", "passed", "unknown")


def summary_counts(
    statistic: dict[str, object],
) -> tuple[int, tuple[SummaryCount, ...]]:
    counts = {name: integer_value(statistic.get(name)) for name in SUMMARY_STATUSES}
    total = integer_value(statistic.get("total"))

    if total == 0:
        total = sum(counts.values())

    nonzero_counts = tuple(
        SummaryCount(status=name, count=count)
        for name, count in counts.items()
        if count > 0
    )

    return total, nonzero_counts


def summary_status(statistic: dict[str, object], total: int) -> str:
    if total == 0:
        return "no tests"

    for status in ("failed", "broken", "unknown"):
        if integer_value(statistic.get(status)) > 0:
            return status

    if integer_value(statistic.get("passed")) == total:
        return "passed"

    if integer_value(statistic.get("skipped")) == total:
        return "skipped"

    return "mixed"


def read_summary_data(report: Path) -> tuple[dict, dict] | None:
    summary_path = report / SUMMARY_FILENAME

    if not summary_path.is_file():
        return None

    try:
        raw_summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    if not isinstance(raw_summary, dict):
        return None

    raw_statistic = raw_summary.get("statistic")
    statistic = raw_statistic if isinstance(raw_statistic, dict) else {}
    raw_time = raw_summary.get("time")
    time = raw_time if isinstance(raw_time, dict) else {}
    return statistic, time


def read_report_summary(report: Path) -> ReportSummary | None:
    data = read_summary_data(report)
    if data is None:
        return None
    statistic, time = data
    return report_summary(statistic, time.get("duration"))


def report_summary(statistic: dict | None, duration: object) -> ReportSummary | None:
    if statistic is None:
        return None
    total, count_parts = summary_counts(statistic)

    return ReportSummary(
        status=summary_status(statistic, total),
        counts=count_parts,
        total=total,
        duration_ms=numeric_value(duration),
    )


def entry_sort_key(entry: Path, modified_at: str | None = None) -> tuple[object, ...]:
    entry_job_id = job_id(entry)
    parsed_modified_at = parse_modified_at(read_modified_at(entry) if modified_at is None else modified_at)
    pinned_rank = 0 if entry.name == "master" else 1

    if parsed_modified_at is not None:
        return (
            pinned_rank,
            0,
            -(parsed_modified_at if parsed_modified_at.tzinfo else parsed_modified_at.replace(tzinfo=UTC)).timestamp(),
            -(entry_job_id or 0),
            -stamp.replace(tzinfo=UTC).timestamp() if (stamp := report_datetime(entry)) else 0,
            len(entry.name),
            entry.name,
        )

    if entry_job_id is not None:
        return (pinned_rank, 1, -entry_job_id, entry.name)

    return (pinned_rank, 2, not entry.is_dir(), entry.name.casefold(), entry.name)


def report_name(entry: Path) -> bool:
    return entry.name.startswith(JOB_PREFIX) or report_datetime(entry) is not None


def has_nested_index(folder: Path) -> bool:
    return any(child.is_dir() and (report_name(child) or (child / INDEX_FILENAME).is_file())
               for child in folder.iterdir() if not child.is_symlink())


def incomplete_report(entry: Path) -> bool:
    return (entry.is_dir() and (report_name(entry) or (entry / SUMMARY_FILENAME).is_file())
            and not (entry / INDEX_FILENAME).is_file() and not has_nested_index(entry))


def iter_entries(folder: Path) -> list[Path]:
    return [entry for entry in folder.iterdir() if entry.name not in HIDDEN_INDEX_ENTRIES
            and not entry.is_symlink() and not incomplete_report(entry)]


def is_report_folder(folder: Path) -> bool:
    page = folder / INDEX_FILENAME
    if not page.is_file() or page.is_symlink():
        return False
    # A legacy namespace may itself have a timestamp as its name.
    if (folder / "widgets").is_dir() or (folder / "data").is_dir():
        return True
    if not report_name(folder) or has_nested_index(folder):
        return False
    with page.open("rb") as stream:
        return NAVIGATION_TAG.encode() not in stream.read(512)


EMPTY_LATEST = b'<!doctype html><meta charset="utf-8"><title>Allure History</title><p>No reports yet.</p>'

REDIRECT_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta http-equiv="refresh" content="0; url={href}">
    <title>Redirecting to latest report...</title>
    <link rel="canonical" href="{href}">
</head>
<body>
    <p>Redirecting to <a href="{href}">latest report</a>...</p>
</body>
</html>
"""


def managed_alias(body):
    if body == EMPTY_LATEST:
        return True
    href = body.partition(b'<link rel="canonical" href="')[2].partition(b'"')[0]
    return bool(href) and body == REDIRECT_HTML_TEMPLATE.format(href=href.decode()).encode()


def default_namespace(value: str = "") -> str:
    name = value or os.environ.get("ALLURE_DEFAULT_NS") or "master"
    if not isinstance(name, str) or "/" in name or name.strip() != name:
        raise ValueError("Invalid default namespace")
    return report_group_path(name, "", "").name


def has_reports(folder: Path) -> bool:
    return is_indexable_folder(folder) and any(
        is_report_folder(p) for p in folder.iterdir()
        if p.name not in HIDDEN_INDEX_ENTRIES and not p.is_symlink())


def child_links(entries, destination):
    links = {}
    for entry in entries:
        if has_reports(entry):
            links[entry.name] = "namespace"
        elif (destination / entry.name / LATEST_DIRNAME / INDEX_FILENAME).is_file():
            links[entry.name] = "project"
    return links


def generate_latest_alias(
    folder: Path, latest_report: Path | None, *, output_folder: Path | None = None,
    root: Path | None = None, report_base_url: str = "", default_ns: str = "", links=None,
) -> Path | None:
    if latest_report:
        relative_path = report_href(latest_report, root, report_base_url)
        if not report_base_url:
            relative_path = "../" + relative_path
    else:
        primary = folder / default_namespace(default_ns or saved_navigation(folder).get("default_namespace", ""))
        if not (has_reports(primary) if links is None else links.get(primary.name) == "namespace"):
            alias = (output_folder or folder) / LATEST_DIRNAME / INDEX_FILENAME
            if alias.is_file() and not alias.is_symlink() and managed_alias(alias.read_bytes()):
                alias.write_bytes(EMPTY_LATEST)
                return alias
            return None
        relative_path = "../" + link_for(primary) + "latest/"

    latest_dir = (output_folder or folder) / LATEST_DIRNAME
    latest_dir.mkdir(exist_ok=True)
    index_path = latest_dir / INDEX_FILENAME
    index_path.write_text(
        REDIRECT_HTML_TEMPLATE.format(href=escape(relative_path, quote=True)),
        encoding="utf-8",
    )
    return index_path


def iter_report_folders(folder: Path) -> list[Path]:
    reports: list[Path] = []

    if not folder.is_dir():
        return reports

    if is_report_folder(folder):
        return [folder]

    for entry in folder.iterdir():
        if entry.name in HIDDEN_INDEX_ENTRIES or not entry.is_dir() or entry.is_symlink():
            continue

        reports.extend(iter_report_folders(entry))

    return reports


def latest_report_for(folder: Path) -> Path | None:
    reports = iter_report_folders(folder)
    direct = [report for report in reports if report.parent == folder]
    return min(direct or reports, key=entry_sort_key, default=None)


def is_indexable_folder(folder: Path) -> bool:
    return (folder.is_dir() and not folder.is_symlink()
            and folder.name not in HIDDEN_INDEX_ENTRIES and not incomplete_report(folder)
            and not is_report_folder(folder))


def validate_namespace(root: Path, group: Path) -> None:
    """Only direct snapshots may live in the publishing namespace."""
    for part in (group, *group.parents):
        folder = root / part
        if not folder.is_dir():
            continue
        for child in folder.iterdir():
            if child.name in HIDDEN_INDEX_ENTRIES or not child.is_dir():
                continue
            snapshot = is_report_folder(child) or incomplete_report(child)
            if snapshot != (part == group):
                raise ValueError(f"Overlapping report namespaces at {folder}: {child.name}")


def iter_index_folders(root: Path) -> list[Path]:
    folders: list[Path] = []

    def collect(folder: Path) -> None:
        folders.append(folder)

        children = sorted(
            (entry for entry in folder.iterdir() if is_indexable_folder(entry)),
            key=lambda entry: (entry.name.casefold(), entry.name),
        )

        for child in children:
            collect(child)

    collect(root)
    return folders


def link_for(entry: Path) -> str:
    suffix = "/" if entry.is_dir() else ""
    return quote(entry.name, safe="") + suffix


def report_href(entry: Path, root: Path | None, report_base_url: str) -> str:
    if report_base_url and root is not None:
        return report_base_url.rstrip("/") + "/" + link_for_path(entry.relative_to(root))
    return quote(entry.name, safe="") + "/"


def label_for(entry: Path) -> str:
    suffix = "/" if entry.is_dir() else ""
    return entry.name + suffix


def link_for_path(path: Path) -> str:
    return "/".join(quote(part, safe="") for part in path.parts) + "/"


def display_path(folder: Path, root: Path | None = None) -> str:
    if root is not None:
        return "/".join([PUBLIC_TITLE, *folder.relative_to(root).parts])
    parts = folder.as_posix().split("/")

    if ROOT_INDEX_DIR not in parts:
        return folder.as_posix()

    public_index = len(parts) - 1 - parts[::-1].index(ROOT_INDEX_DIR)
    suffix_parts = parts[public_index + 1 :]

    return "/".join([PUBLIC_TITLE, *suffix_parts])


def public_suffix_parts(folder: Path, root: Path | None = None) -> list[str] | None:
    if root is not None:
        return list(folder.relative_to(root).parts)
    # Preserve the legacy single-folder helper; recursive indexing always supplies root.
    parts = folder.as_posix().split("/")

    if ROOT_INDEX_DIR not in parts:
        return None

    public_index = len(parts) - 1 - parts[::-1].index(ROOT_INDEX_DIR)
    return parts[public_index + 1 :]


def breadcrumb_html(folder: Path, root: Path | None = None) -> str:
    suffix_parts = public_suffix_parts(folder, root)

    if suffix_parts is None:
        return f"<h1>{escape(folder.as_posix())}</h1>"

    crumbs = [PUBLIC_TITLE, *suffix_parts]
    last_index = len(crumbs) - 1
    html_parts: list[str] = ['<h1 class="breadcrumbs" aria-label="Current location">']

    for index, crumb in enumerate(crumbs):
        if index:
            html_parts.append('<span class="breadcrumb-separator">/</span>')

        levels_up = last_index - index

        if levels_up:
            href = "../" * levels_up
            html_parts.append(
                '<a href="{href}">{label}</a>'.format(
                    href=escape(href, quote=True),
                    label=escape(crumb),
                )
            )
        else:
            html_parts.append(f'<span aria-current="page">{escape(crumb)}</span>')

    html_parts.append("</h1>")
    return "".join(html_parts)


def root_intro_html(folder: Path, root: Path | None = None) -> str:
    if (public_suffix_parts(folder, root) != []
            or os.environ.get(SHOW_INTRO_ENV, "true").lower() not in ("true", "1", "yes")):
        return ""

    return """
        <section class="hero" aria-label="Project summary">
            <h2>{publisher_title}</h2>
            <p>
                Branch-based Allure report history on {pages_name}.
                No server. No database. No external storage.
            </p>
        </section>""".format(
        publisher_title=escape(PUBLISHER_TITLE),
        pages_name=escape(PAGES_NAME),
    ).rstrip()


def entry_title_html(
    entry: Path, is_latest: bool, root: Path | None = None, report_base_url: str = "", *, is_report: bool = False,
) -> str:
    badge = ' <span class="latest-badge">latest</span>' if is_latest else ""

    return (
        '<div class="entry-title">'
        '<a class="entry-link" href="{href}">{label}</a>'
        "{badge}"
        "</div>"
    ).format(
        href=escape(report_href(entry, root, report_base_url) if is_report else link_for(entry), quote=True),
        label=escape(entry.name + "/" if is_report else label_for(entry)),
        badge=badge,
    )


def folder_icon_html() -> str:
    return (
        '<svg class="history-icon" viewBox="0 0 24 24" aria-hidden="true">'
        '<path d="M3 6.5A2.5 2.5 0 0 1 5.5 4h4l2 2h7A2.5 2.5 0 0 1 21 8.5v9A2.5 2.5 0 0 1 18.5 20h-13A2.5 2.5 0 0 1 3 17.5z"/>'
        "</svg>"
    )


def branch_entry_cells(entry: Path, role: str) -> list[str]:
    latest_href = (escape(link_for(entry)) + "latest/") if role == "namespace" else None

    if latest_href:
        latest_content = (
            '<div class="entry-title">'
            '<a class="entry-link latest-report-link" href="{href}">{label}</a>'
            "</div>"
        ).format(
            href=latest_href,
            label=escape(entry.name),
        )
    else:
        latest_content = (
            '<div class="entry-title">'
            '<a class="entry-link" href="{href}">{label}</a>'
            "</div>"
        ).format(
            href=escape(link_for(entry), quote=True),
            label=escape(label_for(entry)),
        )

    if entry.is_dir():
        history_content = (
            '<a class="history-link" href="{href}" '
            'aria-label="Open {label} history" title="Open history">'
            "{icon}</a>"
        ).format(
            href=escape(link_for(entry), quote=True),
            label=escape(entry.name, quote=True),
            icon=folder_icon_html(),
        )
    else:
        history_content = ""

    return [
        f'                <td class="latest-report-cell">{latest_content}</td>',
        (
            '                <td class="history-cell" data-label="History">'
            f"{history_content}</td>"
        ),
    ]


def summary_compact_html(summary: ReportSummary) -> str:
    if not summary.counts:
        return ""

    counts_dict = {c.status: c.count for c in summary.counts}
    failed = counts_dict.get("failed", 0)
    broken = counts_dict.get("broken", 0)
    skipped = counts_dict.get("skipped", 0)
    passed = counts_dict.get("passed", 0)
    unknown = counts_dict.get("unknown", 0)

    issues = failed + broken + unknown

    tooltip_parts = []
    for s in ("failed", "broken", "skipped", "passed", "unknown"):
        c = counts_dict.get(s, 0)
        if c > 0:
            tooltip_parts.append(f"{s.capitalize()}: {c}")
    tooltip = " \u00b7 ".join(tooltip_parts)

    if issues > 0:
        label = f"{issues} issue"
        if issues != 1:
            label += "s"
        label += f" \u00b7 {summary.total} total"
        css_class = "issue"
    elif passed > 0:
        label = f"{passed} passed"
        css_class = "passed"
    else:
        label = f"{skipped} skipped"
        css_class = "skipped"

    return (
        '<span class="summary-compact {css_class}" '
        'title="{tooltip}">{label}</span>'
    ).format(
        css_class=escape(css_class),
        tooltip=escape(tooltip, quote=True),
        label=escape(label),
    )


def report_summary_cells(
    entry: Path, summary: ReportSummary | None, root: Path | None = None, report_base_url: str = "",
) -> list[str]:
    if summary is None:
        counts = "n/a"
        duration = "n/a"
    else:
        issues = summary.status in ("failed", "broken", "unknown")
        inner = summary_compact_html(summary)
        if issues:
            suffix = "#categories"
            counts = '<a href="{href}">{inner}</a>'.format(
                href=escape(report_href(entry, root, report_base_url) + suffix, quote=True),
                inner=inner,
            )
        else:
            counts = inner
        duration = format_duration(summary.duration_ms)

    return [
        (
            '                <td class="result-cell" '
            'data-label="Result">{counts}</td>'
        ).format(counts=counts if summary is not None else escape(counts)),
        (
            '                <td class="duration-cell" data-label="Duration">'
            "{duration}</td>"
        ).format(duration=escape(duration)),
    ]


def entry_row(
    entry: Path,
    latest_report: Path | None,
    summaries: dict[Path, ReportSummary | None],
    show_branch_navigation: bool,
    root: Path | None = None,
    report_base_url: str = "",
    role: str = "",
    modified_at: str = "",
) -> list[str]:
    title = entry_title_html(entry, latest_report == entry, root, report_base_url, is_report=entry in summaries)
    summary_cells = report_summary_cells(entry, summaries.get(entry), root, report_base_url) if summaries else []
    primary_cells = (
        branch_entry_cells(entry, role)
        if show_branch_navigation
        else [f'                <td class="name-cell">{title}</td>']
    )

    if not summaries:
        if role == "project":
            href = escape(link_for(entry) + "latest/", quote=True)
            primary_cells[0] = primary_cells[0].replace(
                "</td>", f' <a class="latest-report-link" href="{href}">latest</a></td>')
        return ['            <tr data-list-row>', *primary_cells, "            </tr>"]
    if entry in summaries and not modified_at:
        modified_at = "n/a"
    return [
        '            <tr data-list-row>',
        *primary_cells,
        *summary_cells,
        (
            '                <td class="modified-cell" data-label="Modified">'
            f"{escape(format_entry_modified_at(entry, modified_at))}</td>"
        ),
        "            </tr>",
    ]


def empty_row(column_count: int) -> list[str]:
    return [
        "            <tr>",
        f'                <td class="name-cell" colspan="{column_count}">No reports yet.</td>',
        "            </tr>",
    ]


def list_controls_html(
    entries: list[Path],
    desktop_batch_size: int,
    mobile_batch_size: int,
) -> str:
    if not entries or (desktop_batch_size <= 0 and mobile_batch_size <= 0):
        return ""

    return """
        <div class="list-controls" hidden>
            <span class="list-count" aria-live="polite"></span>
            <button class="show-more" type="button">Show more...</button>
        </div>""".rstrip()


def generator_footer_html() -> str:
    show_footer = os.environ.get(SHOW_FOOTER_ENV, "true").strip().lower()
    if show_footer not in ("true", "1", "yes"):
        return ""

    version = os.environ.get(VERSION_ENV, "").strip()
    if version in MOVING_REF_VERSIONS:
        version = ""
    version_url = os.environ.get(VERSION_URL_ENV, "").strip() or GENERATOR_URL

    parts = [
        '<span>Generated by <a href="{url}">{name}</a></span>'.format(
            url=escape(GENERATOR_URL, quote=True),
            name=escape(GENERATOR_NAME),
        )
    ]
    if version:
        parts.append('<span class="dot-separator">\u00b7</span>')
        parts.append(
            '<a class="generator-version" href="{url}">{version}</a>'.format(
                url=escape(version_url, quote=True),
                version=escape(version),
            )
        )

    return (
        '<footer class="generator-footer">'
        '<span class="generator-footer-content">{text}</span>'
        '</footer>'
    ).format(text=" ".join(parts))


def navigation_json(folder: Path, latest: Path | None, summaries: dict[Path, ReportSummary | None],
                    dates: dict[Path, str], default_ns: str = "", links=None, cached_reports=None) -> str:
    reports = {}
    for entry, summary in summaries.items():
        reports[entry.name] = {
            "modified_at": dates[entry],
            "statistic": {"total": summary.total, **{c.status: c.count for c in summary.counts}} if summary else None,
            "duration": summary.duration_ms if summary else None,
        }
        if DATED_REPORT.fullmatch(entry.name):
            # Empty means a legacy snapshot whose marker has already been checked.
            row = (cached_reports or {}).get(entry.name)
            reports[entry.name]["report_id"] = row.get("report_id", "") if row else dated_report_id(entry)
    record = {"version": 1, "latest": None, "reports": reports}
    if default_ns:
        record["default_namespace"] = default_ns
    if links:
        record["links"] = links
    if latest is not None:
        record["latest"] = {"path": latest.relative_to(folder).as_posix()}
    while True:
        encoded = encode_navigation(record)
        if len(encoded.encode()) <= MAX_NAVIGATION_BYTES or not record["reports"]:
            return encoded
        rows = record["reports"]
        record["reports_truncated"] = True
        record["reports"] = dict(list(rows.items())[:len(rows) // 2])


def encode_navigation(record: dict) -> str:
    # Script data is raw text in HTML. Escape every possible closing tag in JSON.
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")


def build_index_html(
    folder: Path, entries: list[Path], summaries: dict[Path, ReportSummary | None],
    *, root: Path | None = None, report_base_url: str = "",
    default_ns: str, links: dict[str, str], dates: dict[Path, str], cached_reports=None,
) -> str:
    title = display_path(folder, root)
    desktop_batch_size, mobile_batch_size = configured_list_batch_sizes()
    latest_report = next(iter(summaries), None)
    show_report_summary = bool(summaries)
    show_branch_navigation = not show_report_summary and "namespace" in links.values()
    if not show_report_summary:
        entries.sort(key=lambda item: (not item.is_dir(), item.name != default_ns, item.name.casefold(), item.name))
    column_count = 4 if show_report_summary else 2 if show_branch_navigation else 1
    table_mode_class = "has-summary" if show_report_summary else "directory-index"
    table_headers = (
        """
                    <th class="name-cell">Name</th>
                    <th class="result-cell">Result</th>
                    <th class="duration-cell">Duration</th>""".rstrip()
        if show_report_summary
        else """
                    <th class="latest-report-cell">Latest report</th>
                    <th class="history-cell">History</th>""".rstrip()
        if show_branch_navigation
        else """
                    <th class="name-cell">Name</th>""".rstrip()
    )
    if show_report_summary:
        table_headers += '\n                    <th class="modified-cell">Modified</th>'
    rows: list[str] = []

    if entries:
        for entry in entries:
            rows.extend(
                entry_row(
                    entry,
                    latest_report,
                    summaries,
                    show_branch_navigation,
                    root,
                    report_base_url,
                    links.get(entry.name, ""),
                    dates.get(entry, ""),
                )
            )
    else:
        rows.extend(empty_row(column_count))

    body = "\n".join(rows)
    navigation = navigation_json(folder, latest_report, summaries, dates,
                                 default_ns if show_branch_navigation else "", links, cached_reports)

    return f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    {NAVIGATION_TAG}{navigation}</script>
    <title>{escape(title)}</title>
    <script>
{THEME_INIT_SCRIPT.rstrip()}
    </script>
    <style>
{STYLE.rstrip()}
    </style>
</head>
<body>
    <main>
        <div class="page-header">
            {breadcrumb_html(folder, root)}
            <button class="theme-toggle" type="button" aria-label="Switch theme" title="Switch theme">Theme</button>
        </div>
{root_intro_html(folder, root)}
        <table class="index-table {table_mode_class}" data-progressive-list>
            <thead>
                <tr>
{table_headers}
                </tr>
            </thead>
            <tbody>
{body}
            </tbody>
        </table>
{list_controls_html(entries, desktop_batch_size, mobile_batch_size)}
    </main>
    {generator_footer_html()}
    <script>
{THEME_TOGGLE_SCRIPT.rstrip()}
    </script>
    <script>
{list_reveal_script(desktop_batch_size, mobile_batch_size).rstrip()}
    </script>
</body>
</html>
"""


def index_folder(
    folder: str | Path, *, root: Path | None = None,
    output_dir: Path | None = None, report_base_url: str = "", default_ns: str = "",
    links: dict[str, str] | None = None, cached_reports: dict[str, dict] | None = None,
) -> Path:
    path = Path(folder)
    path.mkdir(parents=True, exist_ok=True)

    print(f"Indexing: {path.as_posix()}/")

    destination = output_dir / path.relative_to(root) if output_dir is not None else path
    destination.mkdir(parents=True, exist_ok=True)
    index_path = destination / INDEX_FILENAME
    default_ns = default_namespace(default_ns or saved_navigation(path).get("default_namespace", ""))
    entries = iter_entries(path)
    dates = {entry: read_modified_at(entry) for entry in entries if is_report_folder(entry)}
    # S3 supplies only live, retained rows. New and repaired reports come from disk.
    cached_reports = cached_reports or {}
    for name, row in cached_reports.items():
        entry = path / name
        entries.append(entry)
        stamp = row.get("modified_at")
        dates[entry] = stamp if isinstance(stamp, str) else ""
    if dates:
        entries.sort(key=lambda entry: entry_sort_key(entry, dates.get(entry, "")))
    summaries = {}
    for entry in entries:
        if entry in dates:
            row = cached_reports.get(entry.name)
            summaries[entry] = report_summary(row["statistic"], row["duration"]) if row else read_report_summary(entry)
    if links is None:
        links = {} if summaries else child_links(entries, destination)
    latest = next(iter(summaries), None)
    index_path.write_text(build_index_html(path, entries, summaries, root=root, default_ns=default_ns,
                                         links=links, dates=dates, report_base_url=report_base_url,
                                         cached_reports=cached_reports), encoding="utf-8")

    generate_latest_alias(path, latest, output_folder=destination,
                          root=root, default_ns=default_ns, links=links,
                          report_base_url=report_base_url)

    return index_path


def index_tree(
    root: str | Path, *, output_dir: Path | None = None, report_base_url: str = "",
) -> list[Path]:
    path = Path(root)
    path.mkdir(parents=True, exist_ok=True)

    rendered = [index_folder(folder, root=path, output_dir=output_dir, report_base_url=report_base_url)
                for folder in reversed(iter_index_folders(path))]
    return rendered[::-1]
