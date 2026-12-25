import json
from pathlib import Path

import pytest

import allure_history
import github_adapter
import gitlab_adapter
from report_paths import report_group_path
from tests.test_public_tree_links import find_local_href_targets, target_exists_in_public_tree


def build_args(tmp_path, group, report_id, keep="1"):
    return [
        "build-report", "--results-dir", str(tmp_path / "results"),
        "--public-dir", str(tmp_path / "public"), "--work-dir", str(tmp_path),
        "--group-path", group, "--report-id", report_id,
        "--pages-base-url", "https://reports.test/prefix",
        "--ci-name", "CI", "--ci-type", "ci", "--build-url", "https://ci.test/1",
        "--build-name", "Run", "--reports-to-keep", keep,
        "--output-file", str(tmp_path / "output.json"),
    ]


def test_retention_uses_report_time_and_rejects_expired_jobs_before_publication(tmp_path):
    from tests.test_allure_history import fake_allure
    from tests.test_existing_reports import snapshot

    results = tmp_path / "results"
    results.mkdir()
    (results / "test-result.json").write_text("{}")
    executable = fake_allure(tmp_path)

    def build(number, day):
        return allure_history.main(build_args(tmp_path, "team", number) + [
            "--modified-at", f"2026-10-{day}T00:00:00Z", "--allure-command", str(executable),
        ])

    assert build("102", 11) == 0
    group = tmp_path / "public/team"
    (group / "history/trend.json").write_text("{}")
    assert build("101", 12) == 0
    assert (group / "job_101/index.html").is_file()
    assert not (group / "job_102").exists()
    assert "../job_101/" in (group / "latest/index.html").read_text()
    (group / "history/trend.json").write_text("{}")
    before = snapshot(group)
    assert build("103", 10) == 1
    assert snapshot(group) == before


def test_custom_groups_restore_their_own_history_and_prune_only_their_snapshots(tmp_path, monkeypatch):
    results = tmp_path / "results"
    results.mkdir()
    (results / "result.json").write_text("{}")
    restored = []

    def generate(command, **kwargs):
        history = results / "history" / "history.json"
        restored.append(json.loads(history.read_text()) if history.exists() else None)
        executor = json.loads((results / "executor.json").read_text())
        output = Path(command[4])
        (output / "history").mkdir(parents=True)
        (output / "widgets").mkdir()
        (output / "index.html").write_text("<html>report</html>")
        (output / "history" / "history.json").write_text(json.dumps(executor["buildOrder"]))
        (output / "widgets" / "summary.json").write_text('{"statistic":{"passed":1,"total":1}}')

    monkeypatch.setattr(allure_history.subprocess, "run", generate)
    first = "dev/qa python/qa-mdsp-latest"
    other = "dev/qa python/other"
    for group, report_id in [(first, "101"), (other, "201"), (first, "102")]:
        assert allure_history.main(build_args(tmp_path, group, report_id)) == 0

    assert restored == [None, None, "101"]
    public = tmp_path / "public"
    group = public / first
    assert not (group / "job_101").exists()
    assert (group / "job_102" / "index.html").is_file()
    assert (public / other / "job_201" / "index.html").is_file()
    assert json.loads((group / "history" / "history.json").read_text()) == "102"
    assert json.loads((public / other / "history" / "history.json").read_text()) == "201"
    assert "../job_102/" in (group / "latest" / "index.html").read_text()
    assert (public / "dev" / ".modified_at").is_file()

    output = json.loads((tmp_path / "output.json").read_text())
    assert output["group_path"] == first
    assert output["snapshot_dir"] == str(group / "job_102")
    assert output["report_url"] == "https://reports.test/prefix/dev/qa%20python/qa-mdsp-latest/job_102/"
    assert json.loads((results / "executor.json").read_text())["reportUrl"] == output["report_url"]
    references = find_local_href_targets(public)
    assert references
    assert all(target_exists_in_public_tree(public, target) for _, _, target in references)


def test_zero_limit_accepts_late_reports_without_moving_latest_back(tmp_path):
    from tests.test_allure_history import fake_allure

    results = tmp_path / "results"
    results.mkdir()
    (results / "test-result.json").write_text("{}")
    group = tmp_path / "public/team"
    newer = group / "job_102"
    newer.mkdir(parents=True)
    (newer / "index.html").write_text("newer")
    (newer / ".modified_at").write_text("2026-10-12T00:00:00Z")

    assert allure_history.main(build_args(tmp_path, "team", "101", keep="0") + [
        "--modified-at", "2026-10-11T00:00:00Z",
        "--allure-command", str(fake_allure(tmp_path)),
    ]) == 0

    assert (group / "job_101/index.html").is_file()
    assert (newer / "index.html").read_text() == "newer"
    assert "../job_102/" in (group / "latest/index.html").read_text()


def test_negative_retention_does_not_touch_results_or_public(tmp_path, monkeypatch):
    results = tmp_path / "results"
    results.mkdir()
    (results / "test-result.json").write_text("{}")
    monkeypatch.setattr(allure_history.subprocess, "run", lambda *a, **k: pytest.fail("Allure invoked"))
    assert allure_history.main(build_args(tmp_path, "team", "1", keep="-1")) == 1
    assert not (results / "executor.json").exists()
    assert not (tmp_path / "public").exists()


@pytest.mark.parametrize("value", [
    "/absolute", "../outside", "team/../outside", "team/./branch", "team//branch", "team/",
    "team\\branch", "team/\nbranch", "team/\x00branch", "team/\x7fbranch",
    "team/history", "team/.history", "team/latest", "team/index.html", "team/.modified_at",
    "team/data", "team/widgets", "team/job_123", "team/job_custom", "team/2026-10-26_09-00-00",
])
def test_group_path_rejects_ambiguous_or_reserved_segments(value):
    with pytest.raises(ValueError):
        report_group_path(value, "dev", "main")


@pytest.mark.parametrize("keep", ["0", "1"])
def test_retry_removes_only_matching_history_before_generation(tmp_path, monkeypatch, keep):
    results = tmp_path / "results"
    results.mkdir()
    (results / "test-result.json").write_text("{}")
    group = tmp_path / "public/team"
    (group / "job_1").mkdir(parents=True)
    (group / "job_1/index.html").write_text("previous")
    history = group / "history"
    history.mkdir()
    urls = ["https://reports.test/prefix/team/job_1/", "https://reports.test/prefix/team/job_11/"]
    trend = [{"reportUrl": url, "buildOrder": i} for url, i in zip(urls, (1, 11))]
    for name in ("history", "categories", "retry", "duration"):
        (history / f"{name}-trend.json").write_text(json.dumps(trend))
    items = [{"reportUrl": url + "/#testresult/id", "status": "passed"} for url in urls]
    previous = {"test": {"items": items, "statistic": {"passed": 40, "total": 40}}}
    (history / "history.json").write_text(json.dumps(previous))

    def generate(command, **kwargs):
        restored = results / "history"
        for path in history.glob("*-trend.json"):
            assert json.loads((restored / path.name).read_text()) == trend[1:]
        data = json.loads((restored / "history.json").read_text())
        assert data["test"]["items"] == items[1:]
        assert data["test"]["statistic"] == {"passed": 39, "total": 39}
        assert json.loads((history / "history.json").read_text()) == previous
        output = Path(command[4])
        (output / "widgets").mkdir(parents=True)
        (output / "index.html").write_text("replacement")
        (output / "widgets/summary.json").write_text('{"statistic":{"total":1}}')

    monkeypatch.setattr(allure_history.subprocess, "run", generate)
    assert allure_history.main(build_args(tmp_path, "team", "1", keep=keep)) == 0
    assert (group / "job_1/index.html").read_text() == "replacement"


def test_group_path_uses_ci_values_literally_without_a_template_language():
    assert report_group_path("проект/Chrome & Firefox", "", "") == Path("проект/Chrome & Firefox")
    assert report_group_path("reports", "ignored", "ignored") == Path("reports")
    assert report_group_path("$PROJECT/$BRANCH", "", "") == Path("$PROJECT/$BRANCH")
    assert report_group_path("", "dev", "main") == Path("dev/main")


@pytest.mark.parametrize("kind", ["report", "symlink", "file"])
def test_build_rejects_conflicting_group_before_changing_results_or_storage(tmp_path, monkeypatch, kind):
    results = tmp_path / "results"
    results.mkdir()
    (results / "result.json").write_text("original results")
    public = tmp_path / "public"
    public.mkdir()
    conflict = public / "existing"
    if kind == "file":
        conflict.write_text("original file")
    elif kind == "symlink":
        conflict.symlink_to(results, target_is_directory=True)
    else:
        (conflict / "widgets").mkdir(parents=True)
        (conflict / "index.html").write_text("original report")
    monkeypatch.setattr(allure_history.subprocess, "run", lambda *a, **k: pytest.fail("Allure invoked"))

    assert allure_history.main(build_args(tmp_path, "existing/child", "1")) == 1
    assert not (results / "executor.json").exists()
    assert not (results / "child").exists()
    assert (results / "result.json").read_text() == "original results"
    if kind == "report":
        assert (conflict / "index.html").read_text() == "original report"


@pytest.mark.parametrize("adapter", [gitlab_adapter, github_adapter])
def test_adapters_pass_group_path_and_use_it_in_report_links(tmp_path, monkeypatch, adapter):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "allure-results").mkdir()
    (tmp_path / "allure-results" / "result.json").write_text("{}")
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "dev/project/browser name")
    monkeypatch.setenv("CI_JOB_ID", "123")
    monkeypatch.setenv("CI_PAGES_URL", "https://reports.test/prefix")
    monkeypatch.setenv("CI_PIPELINE_URL", "https://ci.test/1")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/project")
    monkeypatch.setenv("PAGES_BASE_URL_INPUT", "https://reports.test/prefix")
    monkeypatch.setattr(adapter, "validate_runtime_commands", lambda: None)
    commands = []
    monkeypatch.setattr(adapter, "run_command", lambda command, **kwargs: commands.append(command))

    adapter.build_report()

    assert commands[0][-2:] == ["--group-path", "dev/project/browser name"]
    assert adapter.report_url() == "https://reports.test/prefix/dev/project/browser%20name/job_123/"
    if adapter is github_adapter:
        assert adapter.summary_path() == Path("pages-worktree/public/dev/project/browser name/job_123/widgets/summary.json")


@pytest.mark.parametrize("summary", [None, "invalid", '{"statistic":{"total":0}}'])
def test_empty_generated_report_preserves_previous_snapshot_and_history(tmp_path, monkeypatch, summary):
    results = tmp_path / "results"
    results.mkdir()
    (results / "test-result.json").write_text("{}")
    group = tmp_path / "public/team"
    (group / "job_1").mkdir(parents=True)
    (group / "job_1/index.html").write_text("previous")
    (group / "history").mkdir()
    (group / "history/history.json").write_text("{}")

    def generate(command, **kwargs):
        output = Path(command[4])
        (output / "widgets").mkdir(parents=True)
        (output / "index.html").write_text("empty")
        if summary is not None:
            (output / "widgets/summary.json").write_text(summary)

    monkeypatch.setattr(allure_history.subprocess, "run", generate)
    assert allure_history.main(build_args(tmp_path, "team", "1")) == 1
    assert (group / "job_1/index.html").read_text() == "previous"
    assert (group / "history/history.json").read_text() == "{}"
    assert not (tmp_path / "output.json").exists()


def test_executor_and_history_alone_are_not_test_results(tmp_path, monkeypatch):
    results = tmp_path / "results"
    (results / "history").mkdir(parents=True)
    (results / "executor.json").write_text("{}")
    monkeypatch.setattr(allure_history.subprocess, "run", lambda *a, **k: pytest.fail("Allure invoked"))
    assert allure_history.main(build_args(tmp_path, "team", "1")) == 1
    assert (results / "history").is_dir()
    assert not (tmp_path / "public").exists()


def test_overlapping_generation_preserves_the_published_snapshot(tmp_path, capsys):
    from tests.test_allure_history import fake_allure

    results = tmp_path / "results"
    results.mkdir()
    (results / "test-result.json").write_text("{}")
    group = tmp_path / "public/same"
    snapshot = group / "job_17/index.html"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text("published")
    args = build_args(tmp_path, "same", "17")
    args[args.index("--work-dir") + 1] = str(group)

    assert allure_history.main(args + ["--allure-command", str(fake_allure(tmp_path))]) == 1
    assert "overlap" in capsys.readouterr().err
    assert snapshot.read_text() == "published"
    assert not (results / "executor.json").exists()


@pytest.mark.parametrize("adapter", [github_adapter, gitlab_adapter])
def test_copy_public_dir_preserves_its_source_and_checks_before_removal(tmp_path, monkeypatch, adapter):
    monkeypatch.chdir(tmp_path)
    public = tmp_path / "public"
    public.mkdir()
    index = public / "index.html"
    index.write_text("published")
    monkeypatch.setenv("ALLURE_HISTORY_PUBLIC_DIR", "./public")
    adapter.copy_public_dir()
    assert index.read_text() == "published"

    for source in ("public/nested", ".", "missing"):
        (public / "nested").mkdir(exist_ok=True)
        monkeypatch.setenv("ALLURE_HISTORY_PUBLIC_DIR", source)
        with pytest.raises((ValueError, RuntimeError)):
            adapter.copy_public_dir()
        assert index.read_text() == "published"


@pytest.mark.parametrize("lose_marker", [False, True, "id"])
def test_pages_reuses_dated_path_and_removes_previous_trend_entry(tmp_path, monkeypatch, lose_marker):
    results = tmp_path / "results"
    results.mkdir()
    (results / "result.json").write_text("{}")
    def generate(command, **kwargs):
        out = Path(command[4])
        (out / "history").mkdir(parents=True, exist_ok=True)
        (out / "widgets").mkdir(exist_ok=True)
        (out / "index.html").write_text("report")
        (out / "widgets/summary.json").write_text('{"statistic":{"total":1,"passed":1}}')
        trend = results / "history/history-trend.json"
        previous = json.loads(trend.read_text()) if trend.exists() else []
        (out / "history/history-trend.json").write_text(json.dumps(
            [json.loads((results / "executor.json").read_text())] + previous))
    monkeypatch.setattr(allure_history.subprocess, "run", generate)
    urls = []
    for sha in ("abcd", "1234"):
        if urls and lose_marker:
            marker = next((tmp_path / "public/dev/main").glob("20*/.modified_at"))
            if lose_marker == "id":
                marker.write_text(marker.read_text().splitlines()[0])
            else:
                marker.unlink()
        args = build_args(tmp_path, "dev/main", "72", "0")
        assert allure_history.main(args + ["--report-name-format", "datetime-hash", "--upstream-sha", sha]) == 0
        urls.append(json.loads((tmp_path / "output.json").read_text())["report_url"])
    assert urls[0] == urls[1] and urls[0].endswith("-abcd/")
    assert len(json.loads((tmp_path / "public/dev/main/history/history-trend.json").read_text())) == 1


def test_build_report_honours_cli_branding(tmp_path):
    import subprocess
    import sys
    from tests.test_allure_history import fake_allure

    (tmp_path / "results").mkdir()
    (tmp_path / "results/test-result.json").write_text("{}")
    subprocess.run([sys.executable, allure_history.__file__, *build_args(tmp_path, "team", "7"),
                    "--allure-command", str(fake_allure(tmp_path)), "--public-title", "My pages",
                    "--generator-name", "Local Publisher", "--generator-url", "https://local.test/tool"],
                   check=True)
    page = (tmp_path / "public/team/index.html").read_text()
    assert "My pages" in page and "Local Publisher" in page and "https://local.test/tool" in page


@pytest.mark.parametrize("target", ["dev/app", "dev/app/master/extra"])
def test_pages_refuses_to_overlap_a_namespace_before_generation(tmp_path, target, monkeypatch):
    (tmp_path / "results").mkdir()
    (tmp_path / "results/result.json").write_text("{}")
    report = tmp_path / "public/dev/app/master/job_1"
    report.mkdir(parents=True)
    (report / "index.html").write_text("preserved")
    monkeypatch.setattr(allure_history.subprocess, "run", lambda *a, **k: pytest.fail("Allure invoked"))
    assert allure_history.main(build_args(tmp_path, target, "3")) == 1
    assert (report / "index.html").read_text() == "preserved"
    assert not (tmp_path / "results/executor.json").exists()
