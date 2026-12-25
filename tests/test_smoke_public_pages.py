from urllib.error import HTTPError

import pytest

from smoke_public_pages import public_page_urls, wait_for_public_pages


def test_public_page_urls_cover_environment_branch_latest_and_fresh_report():
    assert public_page_urls(
        "https://example.github.io/project/",
        "dev",
        "feature login",
        "job_123",
    ) == (
        "https://example.github.io/project/dev/",
        "https://example.github.io/project/dev/feature%20login/",
        "https://example.github.io/project/dev/feature%20login/latest/",
        "https://example.github.io/project/dev/feature%20login/job_123/",
    )


def test_wait_for_public_pages_retries_until_every_url_is_available():
    urls = ("https://example.test/dev/", "https://example.test/dev/master/latest/")
    calls = []
    sleeps = []

    def fetch(url):
        calls.append(url)
        if len(calls) <= len(urls):
            raise HTTPError(url, 404, "Not Found", {}, None)
        return 200, url

    wait_for_public_pages(
        urls,
        attempts=2,
        delay_seconds=3,
        fetch=fetch,
        sleep=sleeps.append,
    )

    assert calls == [*urls, *urls]
    assert sleeps == [3]


def test_custom_group_smoke_checks_every_parent_and_the_group_report_urls(monkeypatch):
    import allure_history

    expected = (
        "https://reports.test/prefix/dev/",
        "https://reports.test/prefix/dev/project/",
        "https://reports.test/prefix/dev/project/browser%20name/",
        "https://reports.test/prefix/dev/project/browser%20name/latest/",
        "https://reports.test/prefix/dev/project/browser%20name/job_123/",
    )
    calls = []
    monkeypatch.setattr(allure_history, "wait_for_public_pages", lambda urls, **kwargs: calls.append(urls))
    args = ["--base-url", "https://reports.test/prefix", "--group-path", "dev/project/browser name",
            "--report", "job_123"]
    assert allure_history.main(["smoke", *args]) == 0
    assert calls == [expected]


@pytest.mark.parametrize("option,value", [("--attempts", "0"), ("--delay-seconds", "-1")])
def test_smoke_rejects_invalid_retry_options(option, value, capsys):
    import allure_history

    assert allure_history.main([
        "smoke", "--base-url", "https://reports.test", "--group-path", "dev/main",
        "--report", "job_1", option, value,
    ]) == 1
    assert "--attempts must be positive and --delay-seconds non-negative" in capsys.readouterr().err


def test_wait_for_public_pages_reports_unavailable_urls():
    url = "https://example.test/dev/master/job_123/"

    with pytest.raises(RuntimeError, match="job_123"):
        wait_for_public_pages(
            (url,),
            attempts=1,
            delay_seconds=0,
            fetch=lambda requested_url: (503, requested_url),
        )


@pytest.mark.parametrize("body", [b"", b"<html>Sign in</html>", b"<main>Not found</main>"])
def test_smoke_retries_unexpected_success_pages(monkeypatch, body):
    from io import BytesIO
    import smoke_public_pages as smoke

    urls = public_page_urls("https://reports.test", "dev", "main", "job_42")
    calls = []

    def open_page(request, timeout):
        calls.append(request.full_url)
        response = BytesIO(body)
        response.status = 200
        response.geturl = lambda: "https://reports.test/login" if b"Sign in" in body else request.full_url
        return response

    monkeypatch.setattr(smoke, "urlopen", open_page)
    with pytest.raises(RuntimeError, match="job_42"):
        wait_for_public_pages(urls, attempts=2, delay_seconds=0)
    assert calls == [*urls, *urls]


def test_smoke_checks_the_expected_page_at_each_url(monkeypatch):
    from io import BytesIO
    import smoke_public_pages as smoke

    urls = public_page_urls("https://reports.test", "dev", "main", "job_42")
    pages = {
        urls[0]: b'<table class="index-table branch" data-progressive-list>',
        urls[1]: b'<table class="index-table report" data-progressive-list>',
        urls[2]: b'<meta http-equiv="refresh" content="0; url=../job_42/"><title>Redirecting to latest report...</title>',
        urls[3]: b'<meta name="allure-report-uuid" content="42">',
    }

    def open_page(request, timeout):
        response = BytesIO(pages[request.full_url])
        response.status = 200
        response.geturl = lambda: request.full_url
        return response

    monkeypatch.setattr(smoke, "urlopen", open_page)
    wait_for_public_pages(urls, attempts=1)
    pages[urls[3]] = pages[urls[0]]
    with pytest.raises(RuntimeError, match="job_42"):
        wait_for_public_pages(urls, attempts=1)
