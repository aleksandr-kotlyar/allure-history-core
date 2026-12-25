import argparse
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import shlex
import subprocess
from types import SimpleNamespace

from botocore.exceptions import ClientError
import pytest

import allure_history
import github_adapter
import gitlab_adapter
import generate_index as gui
import s3_adapter as s3
from s3_tree import read_inline
from tests.test_s3_adapter import MemoryS3


GROUP = "dev/project/browser name"
ROOT = f"archive/{GROUP}"
GROUP_LOCK = "archive/" + s3.GROUP_LOCKS + GROUP
PARENT_LOCK = "archive/" + s3.PARENT_LOCK


def embedded(page):
    marker = b'<script id="allure-navigation" type="application/json">'
    assert page.count(marker) == 1
    return json.loads(page.split(marker)[1].split(b"</script>")[0])


class PublishingS3(MemoryS3):
    meta = SimpleNamespace(endpoint_url="https://store.test", region_name="us-east-1",
                           config=SimpleNamespace(s3={"addressing_style": "path"}))

    def run_batch(self, command, *, input, env, check, encoding):
        assert command == ["s5cmd", "--log", "error", "run"]
        assert check and encoding == "utf-8"
        assert env["S3_ENDPOINT_URL"] == self.meta.endpoint_url
        assert env["AWS_REGION"] == self.meta.region_name
        assert env["S3_ADDRESSING_STYLE"] == "path"
        batch = [shlex.split(line) for line in input.splitlines()]
        self.batches.append(batch)
        flags = {"--content-type": "ContentType", "--content-encoding": "ContentEncoding",
                 "--cache-control": "CacheControl"}
        for args in batch:
            assert args[:2] == ["cp", "--raw"]
            source, target = args[-2:]
            if source.startswith("s3://reports/"):
                self.download_file("reports", source.removeprefix("s3://reports/"), target)
            else:
                assert target.startswith("s3://reports/")
                headers = {flags[k]: v for k, v in zip(args[2:-2:2], args[3:-2:2], strict=True)}
                self.upload_file(source, "reports", target.removeprefix("s3://reports/"), ExtraArgs=headers)

    def download_file(self, bucket, key, filename, **kwargs):
        Path(filename).write_bytes(self.get_object(Bucket=bucket, Key=key)["Body"].read())

    def upload_file(self, filename, bucket, key, *, ExtraArgs, **kwargs):
        self.put_object(Bucket=bucket, Key=key, Body=Path(filename).read_bytes(), **ExtraArgs)


@pytest.fixture
def publication(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = PublishingS3()
    client.batches = []
    for number in (1, 2):
        client.add(f"{ROOT}/job_{number}/index.html", b"old report", ContentType="text/html")
        client.add(f"{ROOT}/job_{number}/data/log.txt", b"old attachment")
    client.add(f"{ROOT}/history/history.json", b'"previous trend"')
    client.add(f"{ROOT}/history/obsolete.json", b"obsolete")
    client.add("archive/other/main/job_50/index.html", b"neighbour report", Metadata={"owner": "other"})
    client.add("archive/other/main/job_50/widgets/summary.json", b"{}")
    client.add("archive/other/index.html", b"old neighbour GUI")
    client.add("archive/other/main/index.html", b"old neighbour group GUI")
    client.add("archive/manual.txt", b"keep this file", ContentType="text/plain")
    client.add("outside/keep.bin", b"other prefix")
    results = tmp_path / "allure-results"
    results.mkdir()
    (results / "result.json").write_text("{}")
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", GROUP)
    monkeypatch.setenv("REPORTS_TO_KEEP", "1")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    monkeypatch.setenv("GITHUB_RUN_ID", "3")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.setenv("CI_JOB_ID", "3")
    monkeypatch.setenv("CI_PIPELINE_URL", "https://ci.test/pipelines/3")
    monkeypatch.delenv("CI_PAGES_URL", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GIT_PUSH_TOKEN", raising=False)
    restored = []
    comments = []

    def generate(command, **kwargs):
        if command[0] == "s5cmd":
            return client.run_batch(command, **kwargs)
        previous = results / "history/history.json"
        restored.append(json.loads(previous.read_text()) if previous.is_file() else None)
        output = Path(command[4])
        (output / "history").mkdir(parents=True)
        (output / "widgets").mkdir()
        (output / "data").mkdir()
        (output / "index.html").write_text("<html>new report</html>")
        (output / "app.js").write_text("const report = 3;")
        (output / "data/log.txt").write_text("new attachment")
        (output / "history/history.json").write_text('"new trend"')
        (output / "widgets/summary.json").write_text('{"statistic":{"passed":1,"total":1}}')

    def run_core(command, **kwargs):
        if allure_history.main(command[1:]) != 0:
            raise RuntimeError("Core generation failed")

    monkeypatch.setattr(allure_history.subprocess, "run", generate)
    for provider in (github_adapter, gitlab_adapter):
        monkeypatch.setattr(provider, "validate_runtime_commands", lambda: None)
        monkeypatch.setattr(provider, "run_command", run_core)
    monkeypatch.setattr(github_adapter, "comment_pr", lambda: comments.append(github_adapter.report_url()))
    monkeypatch.setattr(gitlab_adapter, "comment_mr", lambda: comments.append(gitlab_adapter.report_url()))
    args = argparse.Namespace(provider="github", s3_uri="s3://reports/archive", public_url="https://reports.test/base",
                              public_dir="allure-s3/public", public_title="Custom reports")
    return args, client, restored, comments


@pytest.mark.parametrize("provider", ["gitlab", "github"])
def test_s3_job_restores_builds_retains_publishes_and_comments_without_git(publication, provider):
    args, client, restored, comments = publication
    args.provider = provider
    before = deepcopy(client.objects)

    s3.publish_job(args, client)

    assert restored == ["previous trend"]
    assert client.objects[f"{ROOT}/job_3/index.html"]["body"] == b"<html>new report</html>"
    assert client.objects[f"{ROOT}/job_3/data/log.txt"]["body"] == b"new attachment"
    assert client.objects[f"{ROOT}/job_3/index.html"]["ContentType"] == "text/html; charset=utf-8"
    assert client.objects[f"{ROOT}/job_3/app.js"]["ContentType"] in {"text/javascript", "application/javascript"}
    assert client.objects[f"{ROOT}/history/history.json"]["body"] == b'"new trend"'
    assert f"{ROOT}/history/obsolete.json" not in client.objects
    assert not any(f"{ROOT}/job_{number}/" in key for number in (1, 2) for key in client.objects)
    assert b"../job_3/" in client.objects[f"{ROOT}/latest/index.html"]["body"]
    assert b"No server." not in client.objects["archive/index.html"]["body"]
    assert b"Custom reports" in client.objects["archive/index.html"]["body"]
    for key in ("archive/other/main/job_50/index.html", "archive/other/index.html",
                "archive/other/main/index.html", "archive/manual.txt", "outside/keep.bin"):
        assert client.objects[key] == before[key]
        assert ("put", key) not in client.writes
    assert all(key in {"archive/other/index.html", "archive/other/main/index.html"}
               or key.endswith(("/history/history.json", "/history/obsolete.json",
                             "/widgets/summary.json", "/.modified_at",
                             "/" + gui.NAVIGATION_METADATA_FILENAME)) for key in client.reads)
    recursive = {prefix for prefix, delimiter in client.listings if delimiter is None}
    assert recursive == {f"{ROOT}/{name}/" for name in ("history", "job_1", "job_2", "job_3")}
    assert not {GROUP_LOCK, PARENT_LOCK, "archive/" + s3.LOCK_NAME} & client.objects.keys()
    assert comments == ["https://reports.test/base/dev/project/browser%20name/job_3/"]
    if provider == "github":
        assert "report-url=" + comments[0] in Path("outputs").read_text()
        assert f"public-dir={Path(args.public_dir).resolve()}" in Path("outputs").read_text()


def test_s5cmd_batches_only_selected_history_and_assets_before_entry_page(publication):
    args, client, _, _ = publication
    s3.publish_job(args, client)
    downloads, uploads = client.batches
    assert {cmd[-2] for cmd in downloads} == {
        f"s3://reports/{ROOT}/history/{name}.json" for name in ("history", "obsolete")
    }
    assert {cmd[-1] for cmd in uploads} == {
        f"s3://reports/{ROOT}/job_3/{key}" for key in
        (".modified_at", "app.js", "data/log.txt", "history/history.json", "widgets/summary.json")
    }
    entry = client.writes.index(("put", f"{ROOT}/job_3/index.html"))
    assert all(("put", cmd[-1].removeprefix("s3://reports/")) in client.writes[:entry] for cmd in uploads)


def test_failed_batch_download_aborts_publication_and_releases_lock(publication, monkeypatch):
    args, client, restored, comments = publication
    before = deepcopy(client.objects)

    def fail(command, **kwargs):
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(client, "run_batch", fail)
    with pytest.raises(subprocess.CalledProcessError):
        s3.publish_job(args, client)
    assert not restored and not comments
    assert client.objects == before


def test_generation_failure_leaves_remote_reports_history_and_navigation_intact(publication, monkeypatch):
    args, client, _, comments = publication
    before = deepcopy(client.objects)
    def fail_generation(**kwargs):
        raise RuntimeError("generation")

    monkeypatch.setattr(github_adapter, "build_report", fail_generation)
    with pytest.raises(RuntimeError, match="generation"):
        s3.publish_job(args, client)
    assert client.objects == before
    assert not comments


def test_asset_upload_failure_keeps_old_history_and_reports_and_does_not_publish_entry_page(publication):
    args, client, _, comments = publication
    before = deepcopy(client.objects)
    client.fail_key = f"{ROOT}/job_3/data/log.txt"
    with pytest.raises(RuntimeError, match="interrupted upload"):
        s3.publish_job(args, client)
    for key, item in before.items():
        assert client.objects[key] == item
    assert f"{ROOT}/job_3/index.html" not in client.objects
    assert not {GROUP_LOCK, PARENT_LOCK, "archive/" + s3.LOCK_NAME} & client.objects.keys()
    assert not comments


@pytest.mark.parametrize("state", ["empty", "partial", "registered"])
def test_parallel_siblings_keep_both_links_and_histories(publication, monkeypatch, state):
    args, client, restored, _ = publication
    sibling = "dev/project/second"
    monkeypatch.setenv("REPORTS_TO_KEEP", "0")
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "0")
    monkeypatch.setenv("GITHUB_RUN_ID", "13")
    if state == "registered":
        for i, group in enumerate([GROUP, sibling], 10):
            with monkeypatch.context() as job:
                job.setenv("GITHUB_RUN_ID", str(i))
                job.setenv("ALLURE_HISTORY_GROUP_PATH", group)
                seed = deepcopy(args)
                seed.public_dir = f"seed-{i}"
                s3.publish_job(seed, client)
        client.writes.clear()
    elif state == "empty":
        for key in list(client.objects):
            if key.startswith(ROOT + "/"):
                del client.objects[key]

    # Pause the first publisher during generation and complete a second
    # publication before resuming the first. Each job has its own output file.
    build = github_adapter.build_report

    def overlap(**kwargs):
        with monkeypatch.context() as job:
            job.setattr(github_adapter, "build_report", build)
            job.setenv("GITHUB_RUN_ID", "12")
            job.setenv("ALLURE_HISTORY_GROUP_PATH", sibling)
            job.setenv("ALLURE_HISTORY_OUTPUT_FILE", "second.json")
            other = deepcopy(args)
            other.public_dir = "second/public"
            s3.publish_job(other, client)
        build(**kwargs)

    monkeypatch.setattr(github_adapter, "build_report", overlap)
    s3.publish_job(args, client)

    parent = "archive/dev/project/index.html"
    html = client.objects[parent]["body"]
    assert b'href="second/latest/"' in html and b'href="browser%20name/latest/"' in html
    assert client.writes.count(("put", parent)) == (0 if state == "registered" else 2)
    assert restored[-2:] == {
        "empty": [None, None], "partial": [None, "previous trend"], "registered": ["new trend", "new trend"],
    }[state]
    for group, job_id in [(GROUP, 13), (sibling, 12)]:
        assert client.objects[f"archive/{group}/history/history.json"]["body"] == b'"new trend"'
        assert f"../job_{job_id}/".encode() in client.objects[f"archive/{group}/latest/index.html"]["body"]
    assert not any(key.startswith("archive/" + s3.LOCK_DIR + "/") for key in client.objects)


def test_report_lock_survives_until_rollback_finishes(publication, monkeypatch):
    args, client, _, _ = publication
    key = ROOT + "/job_3/index.html"
    client.add(key, b"old report")
    client.fail_key = key
    client.fail_after_write = True
    put = client.put_object
    restored = []

    def during_rollback(**kwargs):
        if kwargs["Key"] == key and kwargs["Body"] == b"old report":
            restored.append(GROUP_LOCK in client.objects)
        return put(**kwargs)

    monkeypatch.setattr(client, "put_object", during_rollback)
    with pytest.raises(RuntimeError, match="lost upload response"):
        s3.publish_job(args, client)
    assert restored == [True]
    assert GROUP_LOCK not in client.objects and PARENT_LOCK not in client.objects


def test_lock_directory_is_reserved_only_at_archive_root(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", s3.LOCK_DIR + "/groups/dev")
    with pytest.raises(ValueError, match="reserved"):
        s3.publish_job(args, client)
    assert not client.writes

    sibling = "archive/dev/project/" + s3.LOCK_DIR
    client.add(sibling + "/job_42/index.html", b"report")
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", GROUP)
    s3.publish_job(args, client)
    assert (s3.LOCK_DIR + "/latest/").encode() in client.objects["archive/dev/project/index.html"]["body"]


def test_same_group_cannot_start_during_generation(publication, monkeypatch):
    args, client, restored, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "0")
    build = github_adapter.build_report

    def overlap(**kwargs):
        other = deepcopy(args)
        other.public_dir = "retry/public"
        before = list(client.listings)
        with pytest.raises(TimeoutError):
            s3.publish_job(other, client)
        assert client.listings == before
        build(**kwargs)

    monkeypatch.setattr(github_adapter, "build_report", overlap)
    s3.publish_job(args, client)
    assert restored == ["previous trend"]


def test_legacy_group_rereads_navigation_after_waiting_for_registration(publication, monkeypatch):
    args, client, _, _ = publication
    client.add(PARENT_LOCK, b"repairing missing pages")

    def repair(seconds):
        client.add(ROOT + "/index.html", b"legacy group")
        client.add(ROOT + "/latest/index.html", b"../job_2/")
        client.add("archive/dev/project/index.html", b"links from another registration")
        client.delete_object(Bucket="reports", Key=PARENT_LOCK, IfMatch=client.objects[PARENT_LOCK]["ETag"])

    monkeypatch.setattr(s3, "sleep", repair)
    s3.publish_job(args, client)
    assert b"../job_3/" in client.objects[ROOT + "/latest/index.html"]["body"]
    assert client.objects["archive/dev/project/index.html"]["body"] == b"links from another registration"


def test_registration_ignores_expired_job_in_legacy_parent_pointer(publication, monkeypatch):
    args, client, _, _ = publication
    sibling = "archive/other/main"
    cache = "archive/other/" + gui.NAVIGATION_METADATA_FILENAME
    client.add(cache, b'{"version":1,"latest":{"path":"main/job_50","modified_at":""}}')
    client.add(sibling + "/latest/index.html", b"../job_50/")
    check = s3.SparseTree.check_unchanged

    def advance(tree):
        if PARENT_LOCK not in client.objects:
            return check(tree)
        client.add(sibling + "/job_51/index.html", b"new report")
        client.add(sibling + "/latest/index.html", b"../job_51/")
        del client.objects[sibling + "/job_50/index.html"]
        check(tree)

    monkeypatch.setattr(s3.SparseTree, "check_unchanged", advance)
    s3.publish_job(args, client)
    assert b'href="other/"' in client.objects["archive/index.html"]["body"]
    assert client.objects[sibling + "/latest/index.html"]["body"] == b"../job_51/"


def test_registration_can_race_with_legacy_sibling_migration(publication, monkeypatch):
    args, client, _, _ = publication
    sibling = "archive/dev/project/legacy"
    cache = sibling + "/" + gui.NAVIGATION_METADATA_FILENAME
    client.add(sibling + "/index.html", b"old GUI")
    client.add(sibling + "/job_9/index.html", b"old report")
    client.add(sibling + "/latest/index.html", b"old redirect")
    client.add(cache, b'{"version":1,"latest":{"path":"job_9","modified_at":""}}')
    check = s3.SparseTree.check_unchanged

    def migrate(tree):
        if PARENT_LOCK not in client.objects:
            return check(tree)
        client.add(sibling + "/index.html", b"new GUI")
        del client.objects[cache]
        check(tree)

    monkeypatch.setattr(s3.SparseTree, "check_unchanged", migrate)
    s3.publish_job(args, client)
    assert b'href="legacy/latest/"' in client.objects["archive/dev/project/index.html"]["body"]


@pytest.mark.parametrize("pause_at", ["job_3/app.js", "history/history.json"])
def test_new_sibling_can_publish_during_first_upload(publication, monkeypatch, pause_at):
    args, client, _, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "new/project/one")
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "0")
    parent = "archive/new/project/index.html"
    first = "archive/new/project/one/"
    put = client.put_object

    def overlap(**kwargs):
        response = put(**kwargs)
        if kwargs["Key"] == first + pause_at:
            with monkeypatch.context() as job:
                job.setenv("ALLURE_HISTORY_GROUP_PATH", "new/project/two")
                job.setenv("GITHUB_RUN_ID", "4")
                job.setenv("ALLURE_HISTORY_OUTPUT_FILE", "second.json")
                other = deepcopy(args)
                other.public_dir = "second/public"
                s3.publish_job(other, client)

            assert b'href="two/latest/"' in client.objects[parent]["body"]
            assert b'href="one/' not in client.objects[parent]["body"]
            assert first + "index.html" not in client.objects
            assert first + "latest/index.html" not in client.objects
        return response

    monkeypatch.setattr(client, "put_object", overlap)
    s3.publish_job(args, client)
    assert client.writes.count(("put", parent)) == 2
    for name, run_id in [("one", 3), ("two", 4)]:
        root = f"archive/new/project/{name}"
        assert f'href="{name}/latest/"'.encode() in client.objects[parent]["body"]
        assert f"../job_{run_id}/".encode() in client.objects[root + "/latest/index.html"]["body"]
        assert client.objects[root + "/history/history.json"]["body"] == b'"new trend"'


@pytest.mark.parametrize("ancestor", ["archive", "archive/new"])
def test_new_group_cannot_upload_inside_an_existing_report(publication, monkeypatch, ancestor):
    args, client, _, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "new/project/one")
    client.add(ancestor + "/index.html", b"existing report")
    client.add(ancestor + "/widgets/summary.json", b"{}")
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="navigation root"):
        s3.publish_job(args, client)
    assert client.objects == before


def test_registration_retry_uploads_without_holding_parent_lock(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "new/project/one")
    client.fail_key = "archive/new/project/index.html"
    with pytest.raises(RuntimeError, match="interrupted"):
        s3.publish_job(args, client)

    Path("job_3").rename("first-generation")
    args.public_dir = "retry/public"
    client.writes.clear()
    s3.publish_job(args, client)
    held = False
    for action, key in client.writes:
        if key == PARENT_LOCK:
            held = action == "put"
        elif "/history/" in key or "/job_3/" in key:
            assert not held
    assert b'href="one/latest/"' in client.objects["archive/new/project/index.html"]["body"]


@pytest.mark.parametrize("active", [False, True])
def test_unfinished_subtree_is_not_registered_by_another_project(publication, monkeypatch, active):
    args, client, _, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "new/project/one")
    client.add("archive/new/other/two/job_4/app.js", b"partial")
    if active:
        client.add("archive/" + s3.GROUP_LOCKS + "new/other/two", b"uploading")
    s3.publish_job(args, client)
    assert b'href="other/' not in client.objects["archive/new/index.html"]["body"]
    assert "archive/new/other/index.html" not in client.objects


def test_registration_does_not_link_failed_first_upload(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "new/project/one")
    client.add("archive/new/project/two/job_4/app.js", b"partial")
    s3.publish_job(args, client)
    assert b'href="two/' not in client.objects["archive/new/project/index.html"]["body"]
    assert "archive/new/project/two/index.html" not in client.objects


@pytest.mark.parametrize("sibling, active", [
    ("new/project/second", True), ("new/project/second", False), ("new/other/second", True),
])
def test_new_group_can_start_upload_while_a_sibling_checks_parents(publication, monkeypatch, sibling, active):
    args, client, _, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "new/project/first")
    check = s3.SparseTree.check_unchanged

    def start_sibling(tree):
        if PARENT_LOCK in client.objects:
            if active:
                client.add("archive/" + s3.GROUP_LOCKS + sibling, b"active")
            client.add(f"archive/{sibling}/job_4/app.js", b"uploading")
        check(tree)

    monkeypatch.setattr(s3.SparseTree, "check_unchanged", start_sibling)
    s3.publish_job(args, client)
    assert f"archive/{sibling}/job_4/app.js" in client.objects
    html = client.objects["archive/new/project/index.html"]["body"]
    assert b'href="first/latest/"' in html and b'href="second/' not in html


def test_waiting_registration_lists_siblings_after_parent_lock(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "new/project/one")
    client.add(PARENT_LOCK, b"registering two")

    def commit_sibling(seconds):
        assert seconds > 0
        # Before the upload only validate the destination path. Discovery of
        # siblings must wait for the other registration to finish.
        assert all(prefix.startswith("archive/new/project/one/") or
                   (delimiter == "/" and prefix in {"archive/", "archive/new/", "archive/new/project/"})
                   for prefix, delimiter in client.listings)
        assert not client.reads
        assert "archive/new/project/one/job_3/index.html" in client.objects
        assert "archive/new/project/one/history/history.json" in client.objects
        sibling = "archive/new/project/two"
        client.add(sibling + "/job_4/index.html", b"report")
        client.add(sibling + "/index.html", b"old GUI")
        client.add(sibling + "/latest/index.html", b"redirect")
        client.add("archive/new/project/index.html", b"first parent")
        client.delete_object(Bucket="reports", Key=PARENT_LOCK, IfMatch=client.objects[PARENT_LOCK]["ETag"])

    monkeypatch.setattr(s3, "sleep", commit_sibling)
    s3.publish_job(args, client)
    parent = "archive/new/project/index.html"
    html = client.objects[parent]["body"]
    assert b'href="one/latest/"' in html and b'href="two/latest/"' in html
    acquired = client.writes.index(("put", PARENT_LOCK))
    released = client.writes.index(("delete", PARENT_LOCK), acquired)
    assert acquired < client.writes.index(("put", parent)) < released
    assert s3.LOCK_DIR.encode() not in client.objects["archive/index.html"]["body"]


def test_registration_tolerates_sibling_replacing_its_latest_report(publication, monkeypatch):
    args, client, _, _ = publication
    s3.publish_job(args, client)
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "dev/project/new")
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    args.public_dir = "new/public"
    check = s3.SparseTree.check_unchanged

    def advance_sibling(tree):
        if PARENT_LOCK not in client.objects:
            return check(tree)
        # The sibling publishes and expires its previous latest while
        # the new group is rendering a link to the stable redirect.
        client.add(ROOT + "/job_5/index.html", b"new report")
        client.add(ROOT + "/index.html", b"updated group")
        client.add(ROOT + "/latest/index.html", b"../job_5/")
        del client.objects[ROOT + "/job_3/index.html"]
        check(tree)

    monkeypatch.setattr(s3.SparseTree, "check_unchanged", advance_sibling)
    s3.publish_job(args, client)
    html = client.objects["archive/dev/project/index.html"]["body"]
    assert b'href="browser%20name/latest/"' in html and b'href="new/latest/"' in html
    assert client.objects[ROOT + "/latest/index.html"]["body"] == b"../job_5/"


def test_navigation_lock_blocks_report_before_history_and_releases_marker(publication, monkeypatch):
    args, client, restored, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "0")
    with s3.navigation_lock(client, "reports", "archive/"):
        before = deepcopy(client.objects)
        with pytest.raises(TimeoutError):
            s3.publish_job(args, client)
        assert not restored and not client.reads
        assert client.objects == before


def test_busy_publisher_waits_and_restores_updated_history(publication, monkeypatch, capsys):
    args, client, restored, _ = publication
    key = GROUP_LOCK
    client.add(key, b"another publisher")
    monkeypatch.delenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", raising=False)

    def finish_first_job(seconds):
        assert seconds > 0
        assert not client.listings and not client.reads and not client.writes
        client.add(f"{ROOT}/history/history.json", b'"just published"')
        client.delete_object(Bucket="reports", Key=key, IfMatch=client.objects[key]["ETag"])

    monkeypatch.setattr(s3, "sleep", finish_first_job)
    s3.publish_job(args, client)
    assert "300s" in capsys.readouterr().err
    assert restored == ["just published"]
    assert key not in client.objects
    assert f"{ROOT}/job_3/index.html" in client.objects


def test_full_report_publication_requires_an_owned_prefix(publication):
    args, client, _, _ = publication
    args.s3_uri = "s3://reports"
    with pytest.raises(ValueError, match="dedicated"):
        s3.publish_job(args, client)
    assert not client.writes


def test_existing_report_cannot_be_used_as_the_storage_root(publication):
    args, client, _, _ = publication
    args.s3_uri = f"s3://reports/{ROOT}/job_1"
    before = deepcopy(client.objects)
    with pytest.raises(ValueError, match="navigation root"):
        s3.publish_job(args, client)
    assert client.objects == before


def test_zero_limit_keeps_all_s3_reports_and_updates_history(publication, monkeypatch):
    args, client, restored, _ = publication
    args.provider = "gitlab"
    monkeypatch.setenv("REPORTS_TO_KEEP", "0")
    for number in range(4, 33):
        client.add(f"{ROOT}/job_{number}/index.html", b"existing report")

    s3.publish_job(args, client)

    assert restored == ["previous trend"]
    assert client.objects[f"{ROOT}/history/history.json"]["body"] == b'"new trend"'
    index = client.objects[f"{ROOT}/index.html"]["body"]
    for number in range(1, 33):
        assert f"{ROOT}/job_{number}/index.html" in client.objects
        assert f"job_{number}/".encode() in index
    assert client.objects[f"{ROOT}/job_1/data/log.txt"]["body"] == b"old attachment"


def test_s3_preserves_its_id_window_even_with_out_of_order_times(publication):
    args, client, _, _ = publication
    client.add(f"{ROOT}/job_2/.modified_at", b"2099-01-01T00:00:00Z")
    s3.publish_job(args, client)
    assert f"{ROOT}/job_2/index.html" not in client.objects
    assert f"{ROOT}/job_3/index.html" in client.objects


def test_retained_reports_and_unrelated_files_are_never_mirrored_or_pruned(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "2")
    client.add(f"{ROOT}/job_2/widgets/summary.json",
               b'{"statistic":{"passed":7,"total":7},"time":{"duration":1234}}')
    client.add(f"{ROOT}/manual.json", b"keep group metadata")
    before = deepcopy(client.objects)

    s3.publish_job(args, client)

    for key in (f"{ROOT}/job_2/index.html", f"{ROOT}/job_2/data/log.txt", f"{ROOT}/manual.json"):
        assert client.objects[key] == before[key]
        assert ("put", key) not in client.writes
        assert key not in client.reads
    assert (f"{ROOT}/job_2/", None) not in client.listings
    assert b"job_2/" in client.objects[f"{ROOT}/index.html"]["body"]
    record = embedded(client.objects[f"{ROOT}/index.html"]["body"])
    assert record["version"] == 1
    assert record["latest"]["path"] == "job_3"
    assert record["reports"]["job_2"]["statistic"] == {"passed": 7, "total": 7}
    assert record["reports"]["job_2"]["duration"] == 1234
    assert set(record["reports"]) == {"job_2", "job_3"}
    assert not any(key.endswith(gui.NAVIGATION_METADATA_FILENAME) for key in client.objects)


@pytest.mark.parametrize("count, keep", [(3, 0), (29, 30)])
def test_repeat_publication_reads_one_index_and_skips_retained_reports(publication, monkeypatch, count, keep):
    args, client, restored, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", str(keep))
    monkeypatch.setenv("GITHUB_RUN_ID", str(count))
    for number in range(3, count):
        client.add(f"{ROOT}/job_{number}/index.html", b"report")
    client.add(f"{ROOT}/job_1/.modified_at", b"2099-01-01T00:00:00Z")
    client.add(f"{ROOT}/job_1/widgets/summary.json",
               b'{"statistic":{"failed":2,"passed":5},"time":{"duration":63200}}')
    legacy = f"{ROOT}/2020-01-02_03-04-05/"
    client.add(legacy + "index.html", b"dated report")
    s3.publish_job(args, client)
    page = f"{ROOT}/index.html"
    before = embedded(client.objects[page]["body"])["reports"]
    client.reads.clear()
    client.listings.clear()
    heads = []
    head = client.head_object

    def track_head(**kwargs):
        heads.append(kwargs["Key"])
        return head(**kwargs)

    monkeypatch.setattr(client, "head_object", track_head)
    monkeypatch.setenv("GITHUB_RUN_ID", str(count + 1))
    args.public_dir = "second/public"
    s3.publish_job(args, client)

    retained = tuple(f"{ROOT}/{name}/" for name in before)
    assert client.reads.count(page) == 1
    assert page not in heads
    assert not any(key.startswith(retained) for key in client.reads + heads)
    assert not any(key.startswith(retained) for key, _ in client.listings)
    assert restored == ["previous trend", "new trend"]
    html = client.objects[page]["body"]
    after = embedded(html)["reports"]
    assert after.pop(f"job_{count + 1}")["statistic"] == {"total": 1, "passed": 1}
    assert after == before
    assert b"2 issues" in html and b"7 total" in html and b"1m 03s" in html
    assert b"../job_1/" in client.objects[f"{ROOT}/latest/index.html"]["body"]


@pytest.mark.parametrize("damage", [
    "legacy", "broken", "version", "boolean-version", "missing-row", "statistic", "status", "duration", "date",
])
def test_repeat_publication_repairs_only_uncached_rows(publication, monkeypatch, damage):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "0")
    summary = f"{ROOT}/job_1/widgets/summary.json"
    client.add(summary, b'{"statistic":{"passed":7}}')
    s3.publish_job(args, client)
    page = f"{ROOT}/index.html"
    record = embedded(client.objects[page]["body"])
    rows = record["reports"]
    if damage == "version":
        record["version"] = 99
    elif damage == "boolean-version":
        record["version"] = True
    elif damage == "missing-row":
        del rows["job_1"]
    elif damage == "statistic":
        rows["job_1"]["statistic"]["passed"] = "broken"
    elif damage == "status":
        rows["job_1"]["statistic"] = {"total": 7, "passd": 7}
    elif damage == "duration":
        rows["job_1"]["duration"] = {}
    elif damage == "date":
        rows["job_1"]["modified_at"] = None
    content = gui.NAVIGATION_TAG.encode() + json.dumps(record).encode() + b"</script>"
    if damage == "legacy":
        content = b"old navigation without JSON"
    elif damage == "broken":
        content = gui.NAVIGATION_TAG.encode() + b"{"
    client.add(page, content)
    client.reads.clear()
    args.public_dir = "second/public"
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    s3.publish_job(args, client)
    assert client.reads.count(summary) == 1
    full_scan = damage in {"legacy", "broken", "version", "boolean-version"}
    assert (f"{ROOT}/job_2/widgets/summary.json" in client.reads) == full_scan
    assert embedded(client.objects[page]["body"])["reports"]["job_1"]["statistic"]["passed"] == 7


def test_cached_rows_follow_live_prefixes_retries_and_retention(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "3")
    client.add(f"{ROOT}/job_2/widgets/summary.json", b'{"statistic":{"failed":7}}')
    s3.publish_job(args, client)
    # A removed report, an imported report and an incomplete upload.
    del client.objects[f"{ROOT}/job_1/index.html"], client.objects[f"{ROOT}/job_1/data/log.txt"]
    client.add(f"{ROOT}/job_8/index.html", b"imported report")
    client.add(f"{ROOT}/job_8/widgets/summary.json", b'{"statistic":{"passed":8}}')
    client.add(f"{ROOT}/job_999/widgets/summary.json", b"{}")
    for number, expected in ((2, {"job_2", "job_3", "job_8"}), (10, {"job_3", "job_8", "job_10"})):
        args.public_dir = f"run-{number}/public"
        monkeypatch.setenv("GITHUB_RUN_ID", str(number))
        s3.publish_job(args, client)
        rows = embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"]
        assert set(rows) == expected
        assert rows[f"job_{number}"]["statistic"]["passed"] == 1
        assert rows["job_8"]["statistic"]["passed"] == 8
    assert f"{ROOT}/job_2/index.html" not in client.objects
    assert f"{ROOT}/job_999/widgets/summary.json" in client.objects


@pytest.mark.parametrize("failure, after_write", [
    ("history/history.json", False), ("index.html", False), ("index.html", True),
])
def test_interrupted_retry_cannot_leave_a_stale_row(publication, monkeypatch, failure, after_write):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "0")
    summary = f"{ROOT}/job_2/widgets/summary.json"
    client.add(summary, b'{"statistic":{"total":7,"failed":7}}')
    s3.publish_job(args, client)
    args.public_dir = "retry/public"
    monkeypatch.setenv("GITHUB_RUN_ID", "2")
    # Fail the final write, after the cached row was invalidated and the snapshot replaced.
    upload = client.upload_file

    def fail_upload(filename, bucket, key, **kwargs):
        if key == f"{ROOT}/{failure}":
            client.fail_key = key
            client.fail_after_write = after_write
        upload(filename, bucket, key, **kwargs)

    monkeypatch.setattr(client, "upload_file", fail_upload)
    with pytest.raises(RuntimeError, match="synthetic"):
        s3.publish_job(args, client)

    monkeypatch.setattr(client, "upload_file", upload)
    assert json.loads(client.objects[summary]["body"])["statistic"]["passed"] == 1
    args.public_dir = "next/public"
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    s3.publish_job(args, client)
    row = embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"]["job_2"]
    assert row["statistic"] == {"total": 1, "passed": 1}


def test_cached_row_cannot_authorize_deleting_an_incomplete_prefix(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "3")
    s3.publish_job(args, client)
    del client.objects[f"{ROOT}/job_1/index.html"]
    before = deepcopy(client.objects)
    args.public_dir = "next/public"
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    with pytest.raises(RuntimeError, match="incomplete"):
        s3.publish_job(args, client)
    assert client.objects == before


def test_group_index_change_between_listing_and_read_aborts_before_upload(publication, monkeypatch):
    args, client, _, _ = publication
    page = f"{ROOT}/index.html"
    client.add(page, b"old page")
    get = client.get_object

    def change_index(**kwargs):
        if kwargs["Key"] == page:
            client.add(page, b"replaced page")
        return get(**kwargs)

    monkeypatch.setattr(client, "get_object", change_index)
    with pytest.raises(RuntimeError, match="navigation changed"):
        s3.publish_job(args, client)
    assert all(key in {GROUP_LOCK, PARENT_LOCK} for _, key in client.writes)


@pytest.mark.parametrize("run_id", ["3", "4"])
def test_existing_namespace_never_visits_parents_or_siblings(publication, monkeypatch, run_id):
    args, client, restored, _ = publication
    s3.publish_job(args, client)
    # Even broken navigation above the namespace is an explicit refresh concern.
    del client.objects["archive/dev/index.html"]
    client.add("archive/index.html", b"custom page")
    before = deepcopy(client.objects)
    client.reads.clear()
    client.writes.clear()
    client.listings.clear()
    heads = []
    head = client.head_object

    def track_head(**kwargs):
        heads.append(kwargs["Key"])
        return head(**kwargs)

    monkeypatch.setattr(client, "head_object", track_head)
    Path("job_3").rename("first-generation")
    monkeypatch.setenv("GITHUB_RUN_ID", run_id)
    args.public_dir = "second/public"
    s3.publish_job(args, client)

    assert restored == ["previous trend", "new trend"]
    assert heads.count("archive/" + s3.LOCK_NAME) == 1
    heads.remove("archive/" + s3.LOCK_NAME)
    assert all(key.startswith(ROOT + "/") for key in client.reads + heads)
    assert all(prefix.startswith(ROOT + "/") for prefix, _ in client.listings)
    assert all(key.startswith(ROOT + "/") or key == GROUP_LOCK for _, key in client.writes)
    for key in before.keys() | client.objects.keys():
        if not key.startswith(ROOT + "/"):
            assert client.objects.get(key) == before.get(key)
    assert f"../job_{run_id}/".encode() in client.objects[f"{ROOT}/latest/index.html"]["body"]
    assert f"job_{run_id}" in embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"]


def test_existing_legacy_namespace_migrates_without_touching_its_parent(publication):
    args, client, _, _ = publication
    parent = "archive/dev/project/index.html"
    client.add(parent, b"existing links")
    client.add(f"{ROOT}/index.html", b"legacy navigation")
    client.add(f"{ROOT}/latest/index.html", b"old redirect")
    s3.publish_job(args, client)
    assert client.objects[parent]["body"] == b"existing links"
    assert all(prefix.startswith(ROOT + "/") for prefix, _ in client.listings)
    assert embedded(client.objects[f"{ROOT}/index.html"]["body"])["latest"]["path"] == "job_3"


def test_new_namespace_adds_stable_links_and_preserves_existing_sibling(publication, monkeypatch):
    args, client, _, _ = publication
    s3.publish_job(args, client)
    previous = {key: obj for key, obj in client.objects.items() if key.startswith(ROOT + "/")}
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "dev/project/alpha")
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    args.public_dir = "second/public"
    s3.publish_job(args, client)

    for key, obj in previous.items():
        assert client.objects[key] == obj
    for folder in ("archive", "archive/dev", "archive/dev/project"):
        html = client.objects[folder + "/index.html"]["body"]
        assert b"job_" not in html
        assert b'<th class="modified-cell">' not in html
        assert embedded(html)["latest"] is None
        assert not embedded(html)["modified_at"]
        assert folder + "/.modified_at" not in client.objects
    parent = client.objects["archive/dev/project/index.html"]["body"]
    assert parent.index(b'href="alpha/latest/"') < parent.index(b'href="browser%20name/latest/"')
    assert b'href="alpha/"' in parent and b'href="browser%20name/"' in parent
    assert b"../job_4/" in client.objects["archive/dev/project/alpha/latest/index.html"]["body"]


def test_failed_parent_upload_does_not_skip_registration_on_retry(publication):
    args, client, _, _ = publication
    client.fail_key = "archive/dev/project/index.html"
    with pytest.raises(RuntimeError, match="interrupted"):
        s3.publish_job(args, client)
    Path("job_3").rename("first-generation")
    args.public_dir = "retry/public"
    s3.publish_job(args, client)
    assert b'href="browser%20name/latest/"' in client.objects["archive/dev/project/index.html"]["body"]
    assert b"../job_3/" in client.objects[f"{ROOT}/latest/index.html"]["body"]


def test_latest_folder_marker_does_not_skip_first_registration(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "new/branch")
    client.add("archive/new/branch/index.html", b"empty directory")
    client.add("archive/new/branch/latest/", b"")
    s3.publish_job(args, client)
    assert b'href="branch/latest/"' in client.objects["archive/new/index.html"]["body"]


def test_sibling_cannot_hide_failed_registration(publication, monkeypatch):
    args, client, _, _ = publication
    parent = "archive/dev/project/index.html"
    client.add(parent, b"old navigation")
    for run_id, group in (("3", GROUP), ("4", "dev/project/sibling")):
        monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", group)
        monkeypatch.setenv("GITHUB_RUN_ID", run_id)
        args.public_dir = f"run-{run_id}/public"
        client.fail_key = parent
        with pytest.raises(RuntimeError, match="interrupted"):
            s3.publish_job(args, client)
    assert client.objects[parent]["body"] == b"old navigation"

    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", GROUP)
    monkeypatch.setenv("GITHUB_RUN_ID", "5")
    args.public_dir = "retry/public"
    s3.publish_job(args, client)
    assert b'href="browser%20name/latest/"' in client.objects[parent]["body"]


@pytest.mark.parametrize("destination", ["main/index.html", "main/latest/index.html"])
def test_failed_neighbour_creation_cannot_cache_broken_links(publication, destination):
    args, client, _, _ = publication
    del client.objects["archive/other/index.html"], client.objects["archive/other/main/index.html"]
    client.fail_key = "archive/other/" + destination
    with pytest.raises(RuntimeError, match="interrupted"):
        s3.publish_job(args, client)
    Path("job_3").rename("first-generation")
    args.public_dir = "retry/public"
    s3.publish_job(args, client)
    assert b'href="main/latest/"' in client.objects["archive/other/index.html"]["body"]
    assert b"job_50/" in client.objects["archive/other/main/index.html"]["body"]
    assert b"../job_50/" in client.objects["archive/other/main/latest/index.html"]["body"]


@pytest.mark.parametrize("destination", ["index.html", "main/index.html", "main/latest/index.html"])
def test_lost_neighbour_response_keeps_destinations_linked(publication, destination):
    args, client, _, _ = publication
    del client.objects["archive/other/index.html"], client.objects["archive/other/main/index.html"]
    client.fail_key = "archive/other/" + destination
    client.fail_after_write = True

    s3.publish_job(args, client)

    assert b'href="main/latest/"' in client.objects["archive/other/index.html"]["body"]
    assert b"job_50/" in client.objects["archive/other/main/index.html"]["body"]
    assert b"../job_50/" in client.objects["archive/other/main/latest/index.html"]["body"]


@pytest.mark.parametrize("foreign", [False, True])
def test_neighbour_cleanup_only_removes_confirmed_own_pages(publication, monkeypatch, foreign):
    args, client, _, _ = publication
    parent = "archive/other/index.html"
    child = "archive/other/main/index.html"
    del client.objects[parent], client.objects[child]
    put = client.put_object

    def interrupt(**kwargs):
        if kwargs["Key"] == child:
            if foreign:
                client.add(child, kwargs["Body"])
            else:
                put(**kwargs)
            raise RuntimeError("interrupted child")
        if kwargs["Key"] == parent:
            raise RuntimeError("interrupted parent")
        return put(**kwargs)

    monkeypatch.setattr(client, "put_object", interrupt)
    with pytest.raises(RuntimeError, match="interrupted child" if foreign else "interrupted parent"):
        s3.publish_job(args, client)
    assert (child in client.objects) == foreign
    assert ("archive/other/main/latest/index.html" in client.objects) == foreign


def test_failed_neighbour_parent_does_not_mark_its_group_as_registered(publication, monkeypatch):
    args, client, _, _ = publication
    parent = "archive/other/index.html"
    del client.objects[parent], client.objects["archive/other/main/index.html"]
    client.fail_key = parent
    with pytest.raises(RuntimeError, match="interrupted"):
        s3.publish_job(args, client)

    # The next publisher may be the affected neighbour itself.
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "other/main")
    monkeypatch.setenv("GITHUB_RUN_ID", "51")
    args.public_dir = "second/public"
    s3.publish_job(args, client)
    assert b'href="main/latest/"' in client.objects[parent]["body"]
    assert b"../job_51/" in client.objects["archive/other/main/latest/index.html"]["body"]


def test_mixed_depth_parent_links_to_project_and_direct_namespace(publication):
    args, client, _, _ = publication
    client.add("archive/dev/legacy/job_11/index.html", b"legacy report")
    s3.publish_job(args, client)
    html = client.objects["archive/dev/index.html"]["body"]
    assert b'href="legacy/latest/"' in html
    assert b'href="project/">project/</a>' in html
    assert b'href="project/browser%20name/latest/"' not in html


def test_cached_neighbour_does_not_require_listing_its_large_archive(publication, monkeypatch):
    args, client, restored, _ = publication
    # Register a second namespace to exercise cached neighbours during creation.
    del client.objects["archive/other/index.html"]
    s3.publish_job(args, client)
    assert embedded(client.objects["archive/other/index.html"]["body"])["latest"] is None
    assert b'href="main/latest/"' in client.objects["archive/other/index.html"]["body"]
    client.add("archive/other/" + gui.NAVIGATION_METADATA_FILENAME, b"stale legacy JSON")
    for number in range(10_000):
        client.add(f"archive/other/main/job_50/data/attachments/{number}.txt", b"old attachment")
    client.listings.clear()
    client.reads.clear()
    client.writes.clear()
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "dev/project/second")
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    args.public_dir = "second/public"

    s3.publish_job(args, client)

    assert restored == ["previous trend", None]
    assert not any(prefix.startswith("archive/other/") for prefix, _ in client.listings)
    assert [key for key in client.reads if key.startswith("archive/other/")] == [
        "archive/other/index.html"]
    assert not any(key.startswith("archive/other/") for _, key in client.writes)
    assert client.objects["archive/other/main/index.html"]["body"] == b"old neighbour group GUI"
    assert b'href="other/"' in client.objects["archive/index.html"]["body"]
    assert b"../job_4/" in client.objects["archive/dev/project/second/latest/index.html"]["body"]


@pytest.mark.parametrize("keep", ["0", "2"])
def test_same_id_retry_removes_only_obsolete_files_in_that_snapshot(publication, monkeypatch, keep):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", keep)
    client.add(f"{ROOT}/job_3/data/obsolete.txt", b"partial failed upload")
    client.add(f"{ROOT}/job_30/data/keep.txt", b"a newer report")

    s3.publish_job(args, client)

    assert f"{ROOT}/job_3/data/obsolete.txt" not in client.objects
    assert f"{ROOT}/job_3/index.html" in client.objects
    assert client.objects[f"{ROOT}/job_30/data/keep.txt"]["body"] == b"a newer report"


def test_cached_sibling_keeps_its_latest_link_in_the_shared_parent(publication, monkeypatch):
    args, client, _, _ = publication
    sibling = "archive/dev/project/other-group"
    client.add(sibling + "/job_99/index.html", b"neighbour report")
    client.add(sibling + "/index.html", b"neighbour GUI")
    cache = sibling + "/" + gui.NAVIGATION_METADATA_FILENAME
    client.add(cache, b'{"version":1,"modified_at":"","latest":{"path":"job_99","modified_at":""}}')
    client.add(sibling + "/latest/index.html", b"redirect")
    s3.publish_job(args, client)
    client.listings.clear()
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    args.public_dir = "second/public"

    s3.publish_job(args, client)

    assert b'href="other-group/latest/"' in client.objects["archive/dev/project/index.html"]["body"]
    assert client.objects[sibling + "/index.html"]["body"] == b"neighbour GUI"
    assert cache in client.objects and ("delete", cache) not in client.writes
    assert cache in client.reads
    assert not any(prefix.startswith(sibling + "/") for prefix, _ in client.listings)


def test_new_custom_group_is_created_without_touching_old_groups(publication, monkeypatch):
    args, client, restored, _ = publication
    group = "teams/QA +/проверка"
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", group)
    before = deepcopy(client.objects)

    s3.publish_job(args, client)

    assert restored == [None]
    assert f"archive/{group}/job_3/index.html" in client.objects
    assert "archive/teams/QA +/index.html" in client.objects
    assert b"QA%20%2B/" in client.objects["archive/teams/index.html"]["body"]
    for key, item in before.items():
        assert client.objects[key] == item
    assert not any(prefix.startswith(ROOT) and delimiter is None for prefix, delimiter in client.listings)


@pytest.mark.parametrize("key", [f"{ROOT}/history/history.json", "archive/index.html",
                                  f"{ROOT}/job_2/widgets/summary.json"])
def test_changed_sources_are_rejected_before_report_upload(publication, monkeypatch, key):
    args, client, _, comments = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "2")
    client.add(f"{ROOT}/job_2/widgets/summary.json", b"{}")
    build = github_adapter.build_report

    def racing_build(**kwargs):
        build(**kwargs)
        client.add(key, b"changed during generation")

    monkeypatch.setattr(github_adapter, "build_report", racing_build)
    with pytest.raises((RuntimeError, ClientError)):
        s3.publish_job(args, client)
    assert client.objects[key]["body"] == b"changed during generation"
    assert all(key in {GROUP_LOCK, PARENT_LOCK} for _, key in client.writes)
    assert not comments


@pytest.mark.parametrize("metadata", [
    {"version": 99},
    {"version": 1, "latest": {"path": "../../escape", "modified_at": ""}},
])
@pytest.mark.parametrize("inline", [False, True])
def test_invalid_cached_paths_or_versions_cannot_modify_reports(publication, metadata, inline):
    args, client, _, _ = publication
    data = json.dumps(metadata).encode()
    if inline:
        client.add("archive/other/index.html", gui.NAVIGATION_TAG.encode() + data + b"</script>")
    else:
        client.add("archive/other/" + gui.NAVIGATION_METADATA_FILENAME, data)
    before = deepcopy(client.objects)
    with pytest.raises(ValueError):
        s3.publish_job(args, client)
    assert client.objects == before
    assert not Path("escape").exists()


def test_index_upload_failure_never_prunes_previous_reports_or_legacy_json(publication):
    args, client, _, _ = publication
    cache = f"{ROOT}/" + gui.NAVIGATION_METADATA_FILENAME
    client.add(cache, b'{"version":1,"modified_at":"","latest":null}', **s3.navigation_headers(cache))
    client.fail_key = f"{ROOT}/index.html"
    with pytest.raises(RuntimeError, match="interrupted upload"):
        s3.publish_job(args, client)
    assert all(f"{ROOT}/job_{number}/index.html" in client.objects for number in (1, 2))
    assert cache in client.objects


def test_folder_markers_are_not_downloaded_and_expired_report_markers_are_removed(publication):
    args, client, restored, _ = publication
    for key in (f"{ROOT}/job_1/", f"{ROOT}/job_1/data/", f"{ROOT}/history/"):
        client.add(key, b"")
    client.add("archive/other/", b"")

    s3.publish_job(args, client)

    assert restored == ["previous trend"]
    assert not any(key.endswith("/") for key in client.reads)
    assert not any(key.startswith(f"{ROOT}/job_1/") for key in client.objects)
    assert "archive/other/" in client.objects


def test_global_gui_refresh_is_explicit_and_can_be_rolled_back(publication, monkeypatch):
    args, client, _, _ = publication
    before = deepcopy(client.objects)
    import boto3
    monkeypatch.setattr(boto3, "client", lambda service: client)

    assert s3.main(["refresh-gui", "--s3-uri", args.s3_uri, "--public-url", args.public_url,
                    "--output-dir", "gui-refresh"]) == 0

    assert client.objects["archive/other/main/index.html"]["body"] != b"old neighbour group GUI"
    assert embedded(client.objects["archive/other/index.html"]["body"])["latest"] is None
    assert b'href="main/latest/"' in client.objects["archive/other/index.html"]["body"]
    assert embedded(client.objects["archive/other/main/index.html"]["body"])["latest"]["path"] == "job_50"
    assert not any(key.endswith(gui.NAVIGATION_METADATA_FILENAME) for key in client.objects)
    for key, item in before.items():
        if "/job_" in key or "/history/" in key:
            assert client.objects[key] == item
    s3.apply_plan(Path("gui-refresh/plan.json").resolve(), client, rollback=True)
    assert client.objects == before


def test_incomplete_upload_is_hidden_from_navigation_and_retention(publication):
    args, client, _, _ = publication
    for group in (ROOT, "archive/other/main"):
        client.add(f"{group}/job_999/widgets/summary.json", b"{}")
        client.add(f"{group}/job_999/.modified_at", b"2099-01-01T00:00:00Z")
    s3.publish_job(args, client)
    assert b"job_999" not in client.objects[f"{ROOT}/index.html"]["body"]
    assert b"../job_3/" in client.objects[f"{ROOT}/latest/index.html"]["body"]
    assert b"../job_50/" in client.objects["archive/other/main/latest/index.html"]["body"]
    assert client.objects["archive/other/index.html"]["body"] == b"old neighbour GUI"
    for group in (ROOT, "archive/other/main"):
        assert f"{group}/job_999/widgets/summary.json" in client.objects


def test_retry_cleans_only_its_own_incomplete_upload(publication):
    args, client, _, _ = publication
    for number in (3, 4):
        client.add(f"{ROOT}/job_{number}/data/obsolete.txt", b"interrupted upload")
    s3.publish_job(args, client)
    assert f"{ROOT}/job_3/index.html" in client.objects
    assert f"{ROOT}/job_3/data/obsolete.txt" not in client.objects
    assert f"{ROOT}/job_4/data/obsolete.txt" in client.objects


@pytest.mark.parametrize("after_write", [False, True])
def test_failed_retry_restores_live_report(publication, after_write):
    args, client, _, comments = publication
    for name in ("index.html", "widgets/summary.json", "app.js"):
        client.add(f"{ROOT}/job_3/{name}", b"original", ContentType="text/plain")
    before = deepcopy(client.objects)
    client.fail_key = f"{ROOT}/job_3/widgets/summary.json"
    client.fail_after_write = after_write
    with pytest.raises(RuntimeError, match="synthetic"):
        s3.publish_job(args, client)
    _, backup, uploads = client.batches
    assert {cmd[-2] for cmd in backup} == {
        f"s3://reports/{ROOT}/job_3/{name}" for name in ("index.html", "widgets/summary.json", "app.js")
    }
    assert all(cmd[-1].startswith(f"s3://reports/{ROOT}/job_3/") for cmd in uploads)
    assert client.objects == before
    assert not comments


@pytest.mark.parametrize("cached", [False, True])
def test_publication_fills_missing_legacy_links_without_replacing_reports(publication, cached):
    args, client, _, _ = publication
    legacy = "archive/dev/legacy"
    client.add(legacy + "/job_11/index.html", b"legacy report")
    if cached:
        client.add(legacy + "/" + gui.NAVIGATION_METADATA_FILENAME, json.dumps({
            "version": 1, "modified_at": "",
            "latest": {"path": "job_11", "modified_at": ""},
        }).encode())

    s3.publish_job(args, client)

    parent = client.objects["archive/dev/index.html"]["body"]
    assert b'href="legacy/latest/"' in parent
    assert b'href="legacy/"' in parent
    assert b'job_11/' in client.objects[legacy + "/index.html"]["body"]
    assert b'../job_11/' in client.objects[legacy + "/latest/index.html"]["body"]
    assert client.objects[legacy + "/job_11/index.html"]["body"] == b"legacy report"
    assert ("put", legacy + "/job_11/index.html") not in client.writes


def test_missing_group_page_keeps_existing_latest_alias(publication):
    args, client, _, _ = publication
    legacy = "archive/dev/legacy"
    client.add(legacy + "/job_11/index.html", b"legacy report")
    alias = legacy + "/latest/index.html"
    client.add(alias, b"custom redirect")

    s3.publish_job(args, client)

    assert legacy + "/index.html" in client.objects
    assert client.objects[alias]["body"] == b"custom redirect"
    assert ("put", alias) not in client.writes


@pytest.mark.parametrize("extra", [{}, {"index_sha256": "a" * 64, "reports": {}}])
def test_migrate_only_updated_core_indexes(publication, extra):
    args, client, _, _ = publication
    cache = f"{ROOT}/" + gui.NAVIGATION_METADATA_FILENAME
    old = {"version": 1, "modified_at": "", "latest": None}
    client.add(cache, json.dumps({**old, **extra}).encode(), **s3.navigation_headers(cache))
    foreign = "archive/dev/" + gui.NAVIGATION_METADATA_FILENAME
    other = json.dumps({**old, "reports": "keep"}).encode()
    client.add(foreign, other, **s3.navigation_headers(foreign))

    s3.publish_job(args, client)
    assert embedded(client.objects[f"{ROOT}/index.html"]["body"])["latest"]["path"] == "job_3"
    assert cache not in client.objects
    assert client.writes.index(("put", f"{ROOT}/index.html")) < client.writes.index(("delete", cache))
    assert client.objects[foreign]["body"] == other


@pytest.mark.parametrize("changed", ["page", "cache"])
def test_migration_protects_legacy_json_if_either_object_changes(publication, monkeypatch, changed):
    args, client, _, _ = publication
    page = f"{ROOT}/index.html"
    cache = f"{ROOT}/" + gui.NAVIGATION_METADATA_FILENAME
    original = b'{"version":1,"modified_at":"","latest":null}'
    client.add(cache, original, **s3.navigation_headers(cache))
    put = client.put_object

    def race(**kwargs):
        response = put(**kwargs)
        if kwargs["Key"] == page:
            client.add(page if changed == "page" else cache, b"concurrent edit")
        return response

    monkeypatch.setattr(client, "put_object", race)
    with pytest.raises((RuntimeError, ClientError)):
        s3.publish_job(args, client)
    assert client.objects[cache]["body"] == (original if changed == "page" else b"concurrent edit")
    assert ("delete", cache) not in client.writes


def test_inline_data_cannot_close_the_script(tmp_path):
    report = tmp_path / "job_1"
    report.mkdir()
    (report / "index.html").touch()
    value = "</ScRiPt><script>alert(1)</script>"
    (report / ".modified_at").write_text(value)
    page = gui.index_folder(tmp_path).read_bytes()
    assert value.encode() not in page
    assert embedded(page)["reports"]["job_1"]["modified_at"] == value


def test_cached_navigation_stops_reading_after_the_json_block():
    data = json.dumps({"version": 1, "reports": {"x": "y" * 1000}}).encode()
    stream = BytesIO(gui.NAVIGATION_TAG.encode() + data + b"</script>" + b"x" * 100_000)
    assert read_inline(stream) == data
    assert stream.tell() < 20_000
