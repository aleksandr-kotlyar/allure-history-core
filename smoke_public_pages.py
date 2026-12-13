from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from report_paths import report_group_path


DEFAULT_ATTEMPTS = 12
DEFAULT_DELAY_SECONDS = 5.0
USER_AGENT = "allure-history-core-pages-smoke"


def public_page_urls(base_url: str, environment: str, branch: str, report: str, *, group_path: str = ""):
    base_url = base_url.rstrip("/")
    group = report_group_path(group_path, environment, branch)
    urls = []
    for part in group.parts:
        base_url += f"/{quote(part, safe='')}"
        urls.append(base_url + "/")
    return (*urls, f"{base_url}/latest/", f"{base_url}/{quote(report, safe='')}/")


def fetch_page(url: str, expected: str) -> tuple[int, str]:
    request = Request(url, headers={"User-Agent": USER_AGENT})

    with urlopen(request, timeout=15) as response:
        status = response.status
        final_url = response.geturl()
        if 200 <= status < 300:
            # All three markers occur near the start of the generated HTML.
            html = response.read(128 * 1024)
            if expected == "report":
                valid = b'name="allure-report-uuid"' in html
            elif expected == "latest":
                valid = (b'<meta http-equiv="refresh" content="0; url=' in html
                         and b"Redirecting to latest report" in html)
            else:
                valid = b'<table class="index-table ' in html and b"data-progressive-list" in html
            if not valid:
                raise ValueError(f"Expected {expected} page, received HTTP {status} from {final_url}")

    return status, final_url


def wait_for_public_pages(
    urls: tuple[str, ...],
    attempts: int = DEFAULT_ATTEMPTS,
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
    fetch: Callable[[str], tuple[int, str]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    failures = {}

    for attempt in range(1, attempts + 1):
        failures = {}

        # public_page_urls puts the latest alias and the snapshot after all group indexes.
        for index, url in enumerate(urls):
            try:
                if fetch is None:
                    expected = "index"
                    if index == len(urls) - 1:
                        expected = "report"
                    elif index == len(urls) - 2:
                        expected = "latest"
                    status, final_url = fetch_page(url, expected)
                else:
                    status, final_url = fetch(url)
                if not 200 <= status < 300:
                    failures[url] = f"HTTP {status}"
                else:
                    print(f"OK {url} -> {final_url} ({status})")
            except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
                failures[url] = str(error)

        if not failures:
            return

        details = "; ".join(f"{url}: {error}" for url, error in failures.items())
        print(f"Attempt {attempt}/{attempts} failed: {details}", file=sys.stderr)

        if attempt < attempts:
            sleep(delay_seconds)

    raise RuntimeError(
        "Public Pages smoke failed: "
        + "; ".join(f"{url}: {error}" for url, error in failures.items())
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify published static Pages navigation and report URLs."
    )
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--environment", default="")
    parser.add_argument("--branch", default="")
    parser.add_argument("--group-path", default="")
    parser.add_argument("--report", required=True)
    parser.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS)
    parser.add_argument("--delay-seconds", type=float, default=DEFAULT_DELAY_SECONDS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)

    if args.attempts < 1 or args.delay_seconds < 0:
        raise SystemExit("--attempts must be positive and --delay-seconds non-negative")

    urls = public_page_urls(
        args.base_url,
        args.environment,
        args.branch,
        args.report,
        group_path=args.group_path,
    )
    wait_for_public_pages(
        urls,
        attempts=args.attempts,
        delay_seconds=args.delay_seconds,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
