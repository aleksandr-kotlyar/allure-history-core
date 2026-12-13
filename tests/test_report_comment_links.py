import pytest

import github_adapter
import gitlab_adapter


@pytest.mark.parametrize("adapter", [github_adapter, gitlab_adapter])
@pytest.mark.parametrize(
    "passed,failed,broken,skipped,unknown,fragment",
    [
        (3, 0, 0, 0, 0, ""),
        (2, 1, 0, 0, 0, "#categories"),
        (2, 0, 1, 0, 0, "#categories"),
        (1, 1, 1, 0, 0, "#categories"),
        (2, 0, 0, 1, 0, ""),
        (0, 0, 0, 0, 1, ""),
        (0, 0, 0, 0, 0, ""),
    ],
)
def test_comment_link_opens_categories_only_for_failures(
    adapter, passed, failed, broken, skipped, unknown, fragment
):
    url = "https://reports.example.test/dev/feature/job_123/"
    statistic = {
        "passed": passed,
        "failed": failed,
        "broken": broken,
        "skipped": skipped,
        "unknown": unknown,
        "total": passed + failed + broken + skipped + unknown,
    }

    body = adapter.render_comment_body(url, statistic)

    assert f"]({url}{fragment})" in body


@pytest.mark.parametrize("adapter", [github_adapter, gitlab_adapter])
@pytest.mark.parametrize("summary,status", [
    ('{"statistic":{"skipped":2}}', "SKIPPED"),
    ('{"statistic":{"unknown":1,"passed":1}}', "UNKNOWN"),
    ('{"statistic":{"skipped":1,"passed":1}}', "MIXED"),
    ('{"statistic":{"total":0}}', "NO RESULTS"),
    ('{"statistic":null}', "NO RESULTS"),
    ("", "NO RESULTS"),
])
def test_comment_does_not_claim_all_tests_passed(tmp_path, adapter, summary, status):
    path = tmp_path / "summary.json"
    if summary:
        path.write_text(summary)
    body = adapter.render_comment_body("https://reports.test/", adapter.load_summary_statistic(path))
    assert f"**{status}**" in body
    assert "PASSED" not in body


def test_gitlab_comment_reads_the_snapshot_linked_in_the_output(tmp_path, monkeypatch):
    import json

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ALLURE_HISTORY_OUTPUT_FILE", "output.json")
    snapshot = tmp_path / "public/team/job_15"
    (snapshot / "widgets").mkdir(parents=True)
    (snapshot / "widgets/summary.json").write_text('{"statistic":{"failed":1}}')
    (tmp_path / "output.json").write_text(json.dumps({
        "snapshot_dir": str(snapshot), "report_url": "https://reports.test/team/job_15/",
    }))
    assert gitlab_adapter.load_summary_statistic(gitlab_adapter.summary_path())["failed"] == 1
