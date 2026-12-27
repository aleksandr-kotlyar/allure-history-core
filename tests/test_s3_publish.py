import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
from threading import Barrier, Event, Lock, local


import shlex
import subprocess
from types import SimpleNamespace

from botocore.exceptions import ClientError, IncompleteReadError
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
        if output.exists():
            assert "--clean" in command
            import shutil
            shutil.rmtree(output)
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
def test_s3_job_restores_builds_publishes_and_comments_without_git(publication, provider):
    args, client, restored, comments = publication
    args.provider = provider
    before = deepcopy(client.objects)

    s3.publish_job(args, client)

    assert restored == ["previous trend"]
    assert client.reads.count(f"{ROOT}/history/history.json") == 1
    assert client.objects[f"{ROOT}/job_3/index.html"]["body"] == b"<html>new report</html>"
    assert client.objects[f"{ROOT}/job_3/data/log.txt"]["body"] == b"new attachment"
    assert client.objects[f"{ROOT}/job_3/index.html"]["ContentType"] == "text/html; charset=utf-8"
    assert client.objects[f"{ROOT}/job_3/app.js"]["ContentType"] in {"text/javascript", "application/javascript"}
    assert client.objects[f"{ROOT}/history/history.json"]["body"] == b'"new trend"'
    assert f"{ROOT}/history/obsolete.json" not in client.objects
    assert all(client.objects[f"{ROOT}/job_{i}/index.html"] == before[f"{ROOT}/job_{i}/index.html"] for i in (1, 2))
    assert b"../job_3/" in client.objects[f"{ROOT}/latest/index.html"]["body"]
    assert b"No server." not in client.objects["archive/index.html"]["body"]
    assert b"Custom reports" in client.objects["archive/index.html"]["body"]
    for key in ("archive/other/main/job_50/index.html", "archive/other/index.html",
                "archive/other/main/index.html", "archive/manual.txt", "outside/keep.bin"):
        assert client.objects[key] == before[key]
        assert ("put", key) not in client.writes
    new_pages = {"archive/index.html", "archive/dev/index.html", "archive/dev/project/index.html",
                 f"{ROOT}/index.html", f"{ROOT}/latest/index.html"}
    assert all(client.reads.count(key) == 1 for key in new_pages)
    assert all(key in new_pages or key in {"archive/other/index.html", "archive/other/main/index.html"}
               or key.endswith(("/history/history.json", "/history/obsolete.json",
                             "/widgets/summary.json", "/.modified_at",
                             "/" + gui.NAVIGATION_METADATA_FILENAME)) for key in client.reads)
    recursive = {prefix for prefix, delimiter in client.listings if delimiter is None}
    assert recursive == {f"{ROOT}/{name}/" for name in ("history", "job_3")}
    assert "archive/" + s3.LOCK_NAME not in client.objects
    assert comments == ["https://reports.test/base/dev/project/browser%20name/job_3/"]
    if provider == "github":
        assert "report-url=" + comments[0] in Path("outputs").read_text()
        assert f"public-dir={Path(args.public_dir).resolve()}" in Path("outputs").read_text()


def test_s5cmd_batches_only_selected_assets_before_entry_page(publication):
    args, client, _, _ = publication
    s3.publish_job(args, client)
    uploads, = client.batches
    assert {cmd[-1] for cmd in uploads} == {
        f"s3://reports/{ROOT}/job_3/{key}" for key in
        (".modified_at", "app.js", "data/log.txt", "history/history.json", "widgets/summary.json")
    }
    entry = client.writes.index(("put", f"{ROOT}/job_3/index.html"))
    assert all(("put", cmd[-1].removeprefix("s3://reports/")) in client.writes[:entry] for cmd in uploads)


def test_failed_legacy_batch_download_aborts_publication_and_releases_lock(publication, monkeypatch):
    args, client, restored, comments = publication
    for name in ("history.json", "obsolete.json"):
        client.objects[f"{ROOT}/.history/{name}"] = client.objects.pop(f"{ROOT}/history/{name}")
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
    assert "archive/" + s3.LOCK_NAME not in client.objects
    assert not comments


def test_failed_first_upload_lists_written_keys_instead_of_checking_each_file(publication, monkeypatch):
    from unittest.mock import Mock

    args, client, _, _ = publication
    s3.publish_job(args, client)
    args.public_dir = "new/public"
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    prefix = f"{ROOT}/job_4/"
    before = deepcopy(client.objects)
    client.fail_key = prefix + "data/log.txt"
    client.fail_after_write = True
    client.listings.clear()
    head = Mock(wraps=client.head_object)
    monkeypatch.setattr(client, "head_object", head)

    with pytest.raises(RuntimeError, match="lost upload response"):
        s3.publish_job(args, client)

    assert client.listings.count((prefix, None)) == 2  # initial inventory and failure cleanup
    assert not any(c.kwargs["Key"].startswith(prefix) for c in head.call_args_list)
    assert client.objects == before


def test_busy_prefix_refuses_publication(publication, monkeypatch):
    monkeypatch.setenv("ALLURE_HISTORY_LOCK_TIMEOUT", "0")
    args, client, _, _ = publication
    client.add("archive/" + s3.LOCK_NAME, b"another publisher")
    before = deepcopy(client.objects)
    with pytest.raises(TimeoutError):
        s3.publish_job(args, client)
    assert client.objects == before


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


def test_report_lock_survives_until_history_rollback_finishes(publication, monkeypatch):
    args, client, _, _ = publication
    key = ROOT + "/history/history.json"
    client.fail_key = key
    client.fail_after_write = True
    put = client.put_object
    restored = []

    def during_rollback(**kwargs):
        if kwargs["Key"] == key and kwargs["Body"] == b'"previous trend"':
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
    restore = s3.SparseTree.restore

    def advance(tree):
        restore(tree)
        assert PARENT_LOCK in client.objects
        client.add(sibling + "/job_51/index.html", b"new report")
        client.add(sibling + "/latest/index.html", b"../job_51/")
        del client.objects[sibling + "/job_50/index.html"]

    monkeypatch.setattr(s3.SparseTree, "restore", advance)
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
    restore = s3.SparseTree.restore

    def migrate(tree):
        restore(tree)
        assert PARENT_LOCK in client.objects
        client.add(sibling + "/index.html", b"new GUI")
        del client.objects[cache]

    monkeypatch.setattr(s3.SparseTree, "restore", migrate)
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
    restore = s3.SparseTree.restore

    def start_sibling(tree):
        restore(tree)
        if PARENT_LOCK in client.objects:
            if active:
                client.add("archive/" + s3.GROUP_LOCKS + sibling, b"active")
            client.add(f"archive/{sibling}/job_4/app.js", b"uploading")

    monkeypatch.setattr(s3.SparseTree, "restore", start_sibling)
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
        # A concurrent registration writes a managed parent, not an arbitrary replacement.
        record = {"version": 1, "latest": None, "reports": {}, "links": {"two": "namespace"}}
        page = (gui.NAVIGATION_TAG + gui.encode_navigation(record) + "</script>").encode()
        client.add("archive/new/project/index.html", page)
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


def test_registration_keeps_an_unmanaged_parent_created_while_waiting(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "new/project/one")
    client.add(PARENT_LOCK, b"busy")
    page = "archive/new/project/index.html"

    def external_write(seconds):
        client.add(page, b"private page")
        del client.objects[PARENT_LOCK]

    monkeypatch.setattr(s3, "sleep", external_write)
    with pytest.raises(s3.IndexChanged, match="Unmanaged"):
        s3.publish_job(args, client)
    assert client.objects[page]["body"] == b"private page"
    assert not any(key.startswith("archive/new/project/one/") for key in client.objects)


def test_registration_tolerates_sibling_replacing_its_latest_report(publication, monkeypatch):
    args, client, _, _ = publication
    s3.publish_job(args, client)
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "dev/project/new")
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    args.public_dir = "new/public"
    restore = s3.SparseTree.restore

    def advance_sibling(tree):
        restore(tree)
        assert PARENT_LOCK in client.objects
        # The sibling publishes and expires its previous latest while
        # the new group is rendering a link to the stable redirect.
        client.add(ROOT + "/job_5/index.html", b"new report")
        client.add(ROOT + "/index.html", b"updated group")
        client.add(ROOT + "/latest/index.html", b"../job_5/")
        del client.objects[ROOT + "/job_3/index.html"]

    monkeypatch.setattr(s3.SparseTree, "restore", advance_sibling)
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


@pytest.mark.parametrize("name", ["job_1", "job_4"])
def test_existing_report_cannot_be_used_as_the_storage_root(publication, name):
    args, client, _, _ = publication
    args.s3_uri = f"s3://reports/{ROOT}/{name}"
    client.add(f"{ROOT}/job_4/index.html", b"allure")
    client.add(f"{ROOT}/job_4/job_5/index.html", b"asset")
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


@pytest.mark.parametrize("legacy_marker", [None, b"2099-01-01T00:00:00Z"])
def test_s3_publication_only_uses_snapshot_markers(publication, monkeypatch, legacy_marker):
    args, client, _, _ = publication
    key = f"{ROOT}/.modified_at"
    if legacy_marker:
        client.add(key, legacy_marker)
    head = client.head_object

    def check_head(**kwargs):
        assert kwargs["Key"] != key
        return head(**kwargs)

    monkeypatch.setattr(client, "head_object", check_head)
    s3.publish_job(args, client)

    assert key not in client.reads
    assert all(written != key for _, written in client.writes)
    assert client.objects.get(key, {}).get("body") == legacy_marker
    assert not (Path(args.public_dir) / GROUP / ".modified_at").exists()
    marker = client.objects[f"{ROOT}/job_3/.modified_at"]["body"].decode()
    row = embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"]["job_3"]
    assert row["modified_at"] == marker.splitlines()[0]
    assert "files_sha256=" not in marker


def test_s3_keeps_out_of_order_reports(publication):
    args, client, _, _ = publication
    client.add(f"{ROOT}/job_2/.modified_at", b"2099-01-01T00:00:00Z")
    s3.publish_job(args, client)
    assert f"{ROOT}/job_2/index.html" in client.objects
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
    assert set(record["reports"]) == {"job_1", "job_2", "job_3"}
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
    alias = f"{ROOT}/latest/index.html"
    assert client.reads.count(alias) == 1
    assert alias not in heads
    assert not any(key.startswith(retained) for key in client.reads + heads)
    assert not any(key.startswith(retained) for key, _ in client.listings)
    assert restored == ["previous trend", "new trend"]
    html = client.objects[page]["body"]
    after = embedded(html)["reports"]
    local = Path(args.public_dir) / GROUP
    assert not any((local / name).exists() for name in before)
    assert (local / f"job_{count + 1}" / "index.html").is_file()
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


def test_cached_rows_follow_live_prefixes_and_retries(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "3")
    client.add(f"{ROOT}/job_2/widgets/summary.json", b'{"statistic":{"failed":7}}')
    s3.publish_job(args, client)
    # A removed report, an imported report and an incomplete upload.
    del client.objects[f"{ROOT}/job_1/index.html"], client.objects[f"{ROOT}/job_1/data/log.txt"]
    client.add(f"{ROOT}/job_8/index.html", b"imported report")
    client.add(f"{ROOT}/job_8/widgets/summary.json", b'{"statistic":{"passed":8}}')
    client.add(f"{ROOT}/job_999/widgets/summary.json", b"{}")
    for number, expected in ((2, {"job_2", "job_3", "job_8"}), (10, {"job_2", "job_3", "job_8", "job_10"})):
        args.public_dir = f"run-{number}/public"
        monkeypatch.setenv("GITHUB_RUN_ID", str(number))
        s3.publish_job(args, client)
        rows = embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"]
        assert set(rows) == expected
        assert rows[f"job_{number}"]["statistic"]["passed"] == 1
        assert rows["job_8"]["statistic"]["passed"] == 8
    assert f"{ROOT}/job_2/index.html" in client.objects
    assert f"{ROOT}/job_999/widgets/summary.json" in client.objects


@pytest.mark.parametrize("failure, after_write", [
    ("history/history.json", False), ("index.html", False), ("index.html", True),
])
def test_next_retry_repairs_interrupted_report_and_replaces_the_row(publication, monkeypatch, failure, after_write):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "0")
    summary = f"{ROOT}/job_2/widgets/summary.json"
    client.add(summary, b'{"statistic":{"total":7,"failed":7}}')
    s3.publish_job(args, client)
    args.public_dir = "retry/public"
    monkeypatch.setenv("GITHUB_RUN_ID", "2")
    before = deepcopy(client.objects)
    client.fail_key = f"{ROOT}/{failure}"
    client.fail_after_write = after_write
    with pytest.raises(RuntimeError, match="synthetic"):
        s3.publish_job(args, client)
    for key in ("index.html", "latest/index.html", "history/history.json"):
        assert client.objects[f"{ROOT}/{key}"] == before[f"{ROOT}/{key}"]
    args.public_dir = "next/public"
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
    s3.publish_job(args, client)
    assert client.objects[f"{ROOT}/job_1/data/log.txt"] == before[f"{ROOT}/job_1/data/log.txt"]
    assert f"{ROOT}/job_1/index.html" not in client.objects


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


@pytest.mark.parametrize("number", [1, 3])
def test_changed_entry_between_retention_and_inventory_is_preserved(publication, monkeypatch, number):
    args, client, _, _ = publication
    entry = f"{ROOT}/job_{number}/index.html"
    client.add(entry, b"old report")
    inventory = s3.inventory

    def change_after_selection(*args, **kwargs):
        client.add(entry, b"edited after selection")
        return inventory(*args, **kwargs)

    monkeypatch.setattr(s3, "inventory", change_after_selection)
    with pytest.raises((RuntimeError, ClientError)):
        s3.publish_job(args, client)
    assert client.objects[entry]["body"] == b"edited after selection"
    assert all(key in {GROUP_LOCK, PARENT_LOCK} for _, key in client.writes)


def test_retained_metadata_is_read_once_and_reflects_changes_during_upload(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "2")
    summary = f"{ROOT}/job_2/widgets/summary.json"
    timestamp = f"{ROOT}/job_2/.modified_at"
    client.add(summary, b'{"statistic":{"passed":2,"total":2}}')
    client.add(timestamp, b"2000-01-01T00:00:00Z")
    upload = client.upload_file

    def change_during_upload(filename, bucket, key, **kwargs):
        if key == f"{ROOT}/job_3/data/log.txt":
            client.add(timestamp, b"2099-01-01T00:00:00Z")
        upload(filename, bucket, key, **kwargs)

    monkeypatch.setattr(client, "upload_file", change_during_upload)
    s3.publish_job(args, client)
    assert b"job_2/" in client.objects[f"{ROOT}/latest/index.html"]["body"]
    assert client.reads.count(summary) == 1
    assert client.reads.count(timestamp) == 1


@pytest.mark.parametrize("count", [2, 29])
def test_warm_index_skips_all_retained_report_requests(publication, monkeypatch, count):
    args, client, restored, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", str(count + 1))
    monkeypatch.setenv("GITHUB_RUN_ID", str(count))
    for number in range(3, count):
        client.add(f"{ROOT}/job_{number}/index.html", b"report")
    client.add(f"{ROOT}/job_1/.modified_at", b"2099-01-01T00:00:00Z")
    client.add(f"{ROOT}/job_1/widgets/summary.json",
               b'{"statistic":{"failed":2,"passed":5},"time":{"duration":63200},"name":"private"}')
    s3.publish_job(args, client)

    client.listings.clear()
    client.reads.clear()
    heads = []
    head = client.head_object

    def track_head(**kwargs):
        heads.append(kwargs["Key"])
        return head(**kwargs)

    monkeypatch.setattr(client, "head_object", track_head)
    monkeypatch.setenv("GITHUB_RUN_ID", str(count + 1))
    args.public_dir = "second/public"
    s3.publish_job(args, client)

    retained = tuple(f"{ROOT}/job_{number}/" for number in range(1, count + 1))
    assert not [key for key in heads + client.reads if key.startswith(retained)]
    assert not [key for key, _ in client.listings if key.startswith(retained)]
    assert restored == ["previous trend", "new trend"]
    assert client.reads.count(f"{ROOT}/history/history.json") == 1
    assert client.reads.count(f"{ROOT}/index.html") == 1
    metadata = json.dumps(embedded(client.objects[f"{ROOT}/index.html"]["body"])).encode()
    assert b"private" not in metadata
    assert set(json.loads(metadata)["reports"]) == {f"job_{i}" for i in range(1, count + 2)}
    html = client.objects[f"{ROOT}/index.html"]["body"]
    assert b"2 issues" in html and b"7 total" in html and b"1m 03s" in html
    assert b"../job_1/" in client.objects[f"{ROOT}/latest/index.html"]["body"]


def test_large_navigation_json_can_be_read_by_its_group_and_neighbours(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "4")
    s3.publish_job(args, client)
    cache = f"{ROOT}/index.html"
    data = embedded(client.objects[cache]["body"])
    # Model a large legacy group without materializing thousands of snapshots.
    data["reports"].update({f"old-{i}": data["reports"]["job_3"] for i in range(20_000)})
    body = json.dumps(data).encode()
    assert len(body) > 2_000_000
    client.add(cache, gui.NAVIGATION_TAG.encode() + body + b"</script>")
    data["latest"]["path"] = "main/job_50"
    client.add(f"archive/other/{gui.NAVIGATION_METADATA_FILENAME}", json.dumps(data).encode())
    client.listings.clear()
    args.public_dir = "second/public"
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    s3.publish_job(args, client)
    assert (f"{ROOT}/job_3/", "/") not in client.listings
    assert not any(prefix.startswith("archive/other/") for prefix, _ in client.listings)
    assert b"old-0" not in client.objects[f"{ROOT}/index.html"]["body"]


def test_oversized_report_map_preserves_readable_latest_pointer(tmp_path, monkeypatch):
    monkeypatch.setattr(gui, "MAX_NAVIGATION_BYTES", 500)
    for i in range(10):
        report = tmp_path / f"job_{i}"
        report.mkdir()
        (report / "index.html").touch()
    summaries = {p: None for p in tmp_path.iterdir()}
    body = gui.navigation_json(tmp_path, tmp_path / "job_9", summaries, dict.fromkeys(summaries, "")).encode()
    assert len(body) <= 500
    record = json.loads(body)
    assert record["latest"]["path"] == "job_9"
    assert 0 < len(record["reports"]) < 10
    assert record["reports_truncated"] is True


def test_warm_index_keeps_legacy_reports_outside_job_retention(publication, monkeypatch):
    args, client, _, _ = publication
    legacy = (f"{ROOT}/2020-01-02_03-04-05/", f"{ROOT}/run-blue/")
    for prefix in legacy:
        client.add(prefix + "index.html", b"report")
        client.add(prefix + "widgets/summary.json", b'{"statistic":{"passed":8}}')
    s3.publish_job(args, client)
    client.reads.clear()
    client.listings.clear()
    args.public_dir = "second/public"
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    s3.publish_job(args, client)
    assert not [key for key, _ in client.listings if key.startswith(legacy)]
    assert not [key for key in client.reads if key.startswith(legacy)]
    assert client.objects[f"{ROOT}/index.html"]["body"].count(b"8 passed") == 2
    assert f"{ROOT}/job_3/index.html" in client.objects


def test_refresh_repairs_partially_restored_job_before_retention(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "3")
    s3.publish_job(args, client)
    del client.objects[f"{ROOT}/job_3/index.html"]
    preview = s3.prepare(argparse.Namespace(s3_uri=args.s3_uri, public_url=args.public_url,
                                            public_title="refresh", output_dir="refresh"), client)
    s3.publish_navigation(preview, client)

    args.public_dir = "second/public"
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    s3.publish_job(args, client)
    rows = embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"]
    assert set(rows) == {"job_1", "job_2", "job_4"}
    assert f"{ROOT}/job_1/index.html" in client.objects


def test_refresh_between_group_listing_and_json_read_keeps_publication_valid(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "4")
    s3.publish_job(args, client)
    client.add(f"{ROOT}/job_1/widgets/summary.json", b'{"statistic":{"passed":17}}')
    preview = s3.prepare(argparse.Namespace(s3_uri=args.s3_uri, public_url=args.public_url,
                                            public_title="refresh", output_dir="refresh"), client)
    get = client.get_object

    def refresh_before_read(**kwargs):
        if kwargs["Key"] == f"{ROOT}/index.html":
            monkeypatch.setattr(client, "get_object", get)
            # Simulate an existing, older writer without namespace locking.
            client.add(f"{ROOT}/index.html", (preview.public / GROUP / "index.html").read_bytes())
        return get(**kwargs)

    monkeypatch.setattr(client, "get_object", refresh_before_read)
    args.public_dir = "second/public"
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    s3.publish_job(args, client)
    html = client.objects[f"{ROOT}/index.html"]["body"]
    assert b"17 passed" in html and b"job_4/" in html


def test_locked_publish_does_not_overwrite_a_conflicting_index(publication, monkeypatch):
    args, client, _, _ = publication
    s3.publish_job(args, client)
    page = f"{ROOT}/index.html"
    before = deepcopy(client.objects)
    build = github_adapter.build_report

    def unexpected_edit(**kwargs):
        build(**kwargs)
        client.add(page, b"changed outside the lock")

    monkeypatch.setattr(github_adapter, "build_report", unexpected_edit)
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    args.public_dir = "second/public"
    with pytest.raises(s3.IndexChanged, match="before publication"):
        s3.publish_job(args, client)
    assert client.objects[page]["body"] == b"changed outside the lock"
    assert {k: v for k, v in client.objects.items() if k != page} == {
        k: v for k, v in before.items() if k != page
    }


@pytest.mark.parametrize("after_write", [False, True])
def test_incomplete_index_uses_refreshed_rows_and_rolls_back_to_fresh_json(publication, monkeypatch, after_write):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "4")
    s3.publish_job(args, client)
    cache = f"{ROOT}/index.html"
    # An unindexed report triggers recovery with live discovery.
    client.add(f"{ROOT}/job_5/index.html", b"legacy")
    old = client.objects[cache]
    build = github_adapter.build_report
    refreshed = {}

    def refresh_during_generation(**kwargs):
        build(**kwargs)
        client.add(f"{ROOT}/job_1/widgets/summary.json", b'{"statistic":{"passed":23}}')
        preview = s3.prepare(argparse.Namespace(s3_uri=args.s3_uri, public_url=args.public_url,
                                                public_title="refresh", output_dir="refresh"), client)
        client.add(cache, (preview.public / GROUP / "index.html").read_bytes())
        refreshed.update(client.objects[cache])
        client.fail_key = cache
        client.fail_after_write = after_write

    monkeypatch.setattr(github_adapter, "build_report", refresh_during_generation)
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    args.public_dir = "second/public"
    error = "lost upload response" if after_write else "interrupted upload"
    with pytest.raises(RuntimeError, match=error):
        s3.publish_job(args, client)
    assert b"23 passed" in (Path(args.public_dir) / GROUP / "index.html").read_bytes()
    assert client.objects[cache] == refreshed != old


@pytest.mark.parametrize("damage", ["legacy", "missing", "invalid", "row", "counts", "new-job"])
def test_s3_rebuilds_missing_or_damaged_report_rows(publication, monkeypatch, damage):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "6")
    cache = f"{ROOT}/index.html"
    summary = f"{ROOT}/job_1/widgets/summary.json"
    client.add(summary, b'{"statistic":{"passed":7}}')
    s3.publish_job(args, client)
    if damage == "missing":
        del client.objects[cache]
    elif damage == "invalid":
        client.add(cache, b"{")
    elif damage == "new-job":
        client.add(f"{ROOT}/job_8/index.html", b"restored report")
        client.add(f"{ROOT}/job_8/widgets/summary.json", b'{"statistic":{"passed":9}}')
    else:
        data = embedded(client.objects[cache]["body"])
        if damage == "legacy":
            data.pop("reports", None)
        elif damage == "counts":
            data["reports"]["job_1"]["statistic"] = {"total": "bad", "passed": "bad"}
        else:
            data["reports"] = {"job_1": {}, "../../escape": {}}
        client.add(cache, gui.NAVIGATION_TAG.encode() + json.dumps(data).encode() + b"</script>")
    client.add(f"{ROOT}/job_999/widgets/summary.json", b"{}")
    for number in (4, 5):
        client.reads.clear()
        args.public_dir = f"run-{number}/public"
        monkeypatch.setenv("GITHUB_RUN_ID", str(number))
        s3.publish_job(args, client)
        html = client.objects[f"{ROOT}/index.html"]["body"]
        assert b"7 passed" in html and b"job_999" not in html
        if damage == "new-job":
            assert b"9 passed" in html
        elif number == 4:
            assert client.reads.count(summary) == 1
        if number == 5:
            assert summary not in client.reads
        rows = embedded(client.objects[cache]["body"])["reports"]
        assert "job_1" in rows and "job_999" not in rows and "../../escape" not in rows


def test_s3_cached_retry_replaces_only_the_retried_row(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "3")
    client.add(f"{ROOT}/job_1/.modified_at", b"2099-01-01T00:00:00Z")
    client.add(f"{ROOT}/job_2/widgets/summary.json", b'{"statistic":{"passed":7}}')
    s3.publish_job(args, client)

    for number in (2, 10):
        args.public_dir = f"run-{number}/public"
        monkeypatch.setenv("GITHUB_RUN_ID", str(number))
        s3.publish_job(args, client)
        html = client.objects[f"{ROOT}/index.html"]["body"]
        assert b"7 passed" not in html and html.count(b'href="job_2/"') == 1
    rows = embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"]
    assert set(rows) == {"job_1", "job_2", "job_3", "job_10"}
    assert b"job_1/" in html
    assert f"{ROOT}/job_1/index.html" in client.objects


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
    assert all(key.startswith(ROOT + "/") or key == "archive/" + s3.LOCK_NAME for key in client.reads + heads)
    assert not any(key.startswith(f"{ROOT}/job_{run_id}/") for key in heads)
    assert sorted(client.listings) == sorted([
        (ROOT + "/", "/"), (f"{ROOT}/history/", None), (f"{ROOT}/job_{run_id}/", None),
    ])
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
        assert "modified_at" not in embedded(html)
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
    # A missing neighbour page is created once and then reused.
    del client.objects["archive/other/index.html"]
    s3.publish_job(args, client)
    assert embedded(client.objects["archive/other/index.html"]["body"])["latest"] is None
    client.add("archive/other/" + gui.NAVIGATION_METADATA_FILENAME, b"stale legacy JSON")
    for number in range(10_000):
        client.add(f"archive/other/main/job_50/data/attachments/{number}.txt", b"old attachment")
    client.listings.clear()
    client.reads.clear()
    client.writes.clear()
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    args.public_dir = "second/public"

    s3.publish_job(args, client)

    assert restored == ["previous trend", "new trend"]
    assert not any(prefix.startswith("archive/other/") for prefix, _ in client.listings)
    assert not any(key.startswith("archive/other/") for key in client.reads)
    assert not any(key.startswith("archive/other/") for _, key in client.writes)
    assert client.objects["archive/other/main/index.html"]["body"] == b"old neighbour group GUI"
    assert b'href="other/"' in client.objects["archive/index.html"]["body"]
    assert b"../job_4/" in client.objects[f"{ROOT}/latest/index.html"]["body"]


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


def test_new_namespace_links_to_cached_sibling_with_path_only_latest(publication):
    args, client, _, _ = publication
    sibling = "archive/dev/project/sibling"
    record = {"version": 1, "latest": {"path": "job_99"}, "reports": {}, "reports_truncated": True}
    page = (gui.NAVIGATION_TAG + gui.encode_navigation(record) + "</script>").encode()
    client.add(sibling + "/index.html", page)
    client.add(sibling + "/job_99/index.html", b"report")
    client.add(sibling + "/latest/index.html", b"redirect")

    s3.publish_job(args, client)

    assert b'href="sibling/latest/"' in client.objects["archive/dev/project/index.html"]["body"]
    assert client.objects[sibling + "/index.html"]["body"] == page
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
                                  f"{ROOT}/job_2/widgets/summary.json", f"{ROOT}/job_2/.modified_at",
                                  f"{ROOT}/job_2/index.html"])
def test_changed_sources_are_rejected_before_report_upload(publication, monkeypatch, key):
    args, client, _, comments = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "2")
    client.add(f"{ROOT}/job_2/widgets/summary.json", b"{}")
    client.add(f"{ROOT}/job_2/.modified_at", b"2000-01-01T00:00:00Z")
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


@pytest.mark.parametrize("phase", ["generation", "upload", "entry", "put", "failed-metadata"])
def test_stale_navigation_cache_does_not_authorize_an_index_edit(publication, monkeypatch, phase):
    args, client, _, comments = publication
    client.add("archive/index.html", b"original")
    metadata = b'{"version":1,"latest":null}'
    if phase != "generation":
        Path("index.html").write_bytes(b"original")
        metadata = json.dumps({"version": 1, "index_sha256": s3.sha256(b"original").hexdigest()}).encode()
    client.add("archive/" + gui.NAVIGATION_METADATA_FILENAME, metadata)
    build = github_adapter.build_report

    def during_build(**kwargs):
        build(**kwargs)
        if phase == "generation":
            client.add("archive/index.html", b"external edit")

    target = {"upload": f"{ROOT}/job_3/data/log.txt", "entry": f"{ROOT}/job_3/index.html",
              "put": "archive/index.html", "failed-metadata": "archive/index.html"}
    put = client.put_object

    def during_put(**kwargs):
        if kwargs["Key"] == target.get(phase):
            target.pop(phase)
            client.add("archive/index.html", b"external edit")
            if phase == "failed-metadata":
                raise RuntimeError("interrupted upload")
        return put(**kwargs)

    monkeypatch.setattr(github_adapter, "build_report", during_build)
    monkeypatch.setattr(client, "put_object", during_put)
    with pytest.raises(RuntimeError, match="interrupted upload" if phase == "failed-metadata" else "index"):
        s3.publish_job(args, client)
    assert client.objects["archive/index.html"]["body"] == b"external edit"
    assert f"{ROOT}/job_3/index.html" not in client.objects
    assert client.objects[f"{ROOT}/history/history.json"]["body"] == b'"previous trend"'
    assert not comments


@pytest.mark.parametrize("replace_on_read", [False, True])
def test_refresh_of_same_latest_report_updates_index_version(publication, monkeypatch, replace_on_read):
    args, client, _, _ = publication

    def refresh(title):
        preview = s3.prepare(argparse.Namespace(s3_uri=args.s3_uri, public_url=args.public_url,
                                                public_title=title, output_dir=title), client)
        s3.publish_navigation(preview, client)
        return embedded(client.objects["archive/index.html"]["body"])

    before = refresh("first")
    first = client.objects["archive/index.html"]
    after = refresh("second")
    assert before["latest"] == after["latest"]
    assert first != client.objects["archive/index.html"]

    # A concurrent publisher may see the new metadata just before the HTML.
    second = client.objects["archive/index.html"]
    client.objects["archive/index.html"] = first
    build = github_adapter.build_report
    get = client.get_object

    def finish_refresh(**kwargs):
        build(**kwargs)
        if replace_on_read:
            client.add("archive/index.html", b"short interim page")
        else:
            client.objects["archive/index.html"] = second

    def read(**kwargs):
        if replace_on_read and kwargs["Key"] == "archive/index.html":
            client.objects["archive/index.html"] = second
        return get(**kwargs)

    monkeypatch.setattr(github_adapter, "build_report", finish_refresh)
    monkeypatch.setattr(client, "get_object", read)
    s3.publish_job(args, client)
    assert f"{ROOT}/job_3/index.html" in client.objects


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


def test_folder_markers_are_not_downloaded_or_pruned_from_retained_reports(publication):
    args, client, restored, _ = publication
    for key in (f"{ROOT}/job_1/", f"{ROOT}/job_1/data/", f"{ROOT}/history/"):
        client.add(key, b"")
    client.add("archive/other/", b"")

    s3.publish_job(args, client)

    assert restored == ["previous trend"]
    assert not any(key.endswith("/") for key in client.reads)
    assert f"{ROOT}/job_1/data/" in client.objects
    assert "archive/other/" in client.objects


@pytest.mark.parametrize("command", ["index", "refresh-gui"])
def test_gui_commands_write_only_html_and_only_refresh_publishes(publication, monkeypatch, command):
    args, client, _, _ = publication
    before = deepcopy(client.objects)
    import boto3
    monkeypatch.setattr(boto3, "client", lambda service: client)

    output = Path("gui-refresh")
    assert s3.main([command, "--s3-uri", args.s3_uri, "--public-url", args.public_url,
                    "--output-dir", str(output)]) == 0
    assert list(output.iterdir()) == [output / "public"]
    assert {path.name for path in output.rglob("*") if path.is_file()} == {"index.html"}
    root = (output / "public/index.html").read_bytes()
    if command == "index":
        assert not client.writes
        assert client.objects == before
        return

    assert client.objects["archive/index.html"]["body"] == root

    assert client.objects["archive/other/main/index.html"]["body"] != b"old neighbour group GUI"
    assert embedded(client.objects["archive/other/index.html"]["body"])["latest"] is None
    assert not any(key.endswith(gui.NAVIGATION_METADATA_FILENAME) for key in client.objects)
    for key, item in before.items():
        if "/job_" in key or "/history/" in key:
            assert client.objects[key] == item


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


@pytest.mark.parametrize("with_history", [False, True])
def test_sibling_does_not_publish_an_unfinished_first_group(publication, with_history):
    args, client, _, _ = publication
    pending = "archive/dev/new/browser"
    client.add(f"{pending}/job_9/data/log.txt", b"upload in progress")
    if with_history:
        client.add(f"{pending}/history/history.json", b"{}")
    client.add("archive/dev/empty/index.html", b"existing navigation")
    client.add("archive/dev/legacy/.history/history.json", b"{}")
    s3.publish_job(args, client)
    parent = client.objects["archive/dev/index.html"]["body"]
    assert b'href="new/"' not in parent
    assert b'href="legacy/"' in parent and b'href="empty/"' in parent
    assert not any(key.startswith("archive/dev/new/") for _, key in client.writes)
    assert f"{pending}/job_9/data/log.txt" in client.objects


def test_retry_cleans_only_its_own_incomplete_upload(publication):
    args, client, _, _ = publication
    for number in (3, 4):
        client.add(f"{ROOT}/job_{number}/data/obsolete.txt", b"interrupted upload")
    s3.publish_job(args, client)
    assert f"{ROOT}/job_3/index.html" in client.objects
    assert f"{ROOT}/job_3/data/obsolete.txt" not in client.objects
    assert f"{ROOT}/job_4/data/obsolete.txt" in client.objects


@pytest.mark.parametrize("after_write", [False, True])
@pytest.mark.parametrize("failure", ["data/log.txt", "widgets/summary.json", "index.html"])
def test_failed_retry_reuploads_without_backing_up_the_report(publication, failure, after_write):
    args, client, _, comments = publication
    s3.publish_job(args, client)
    prefix = f"{ROOT}/job_3/"
    client.add(prefix + "app.js", b"old asset")
    client.add(prefix + "obsolete.txt", b"old attachment")
    client.add(f"{ROOT}/history/history.json", b'"previous trend"', Metadata={"owner": "original"})
    before = deepcopy(client.objects)
    client.reads.clear()
    client.writes.clear()
    comments.clear()
    args.public_dir = "interrupted"
    client.fail_key = prefix + failure
    client.fail_after_write = after_write

    with pytest.raises(RuntimeError, match="synthetic"):
        s3.publish_job(args, client)

    assert not comments
    assert client.objects[prefix + "app.js"]["body"] == b"const report = 3;"
    assert prefix + "obsolete.txt" in client.objects
    assert {k: v for k, v in client.objects.items() if not k.startswith(prefix)} == {
        k: v for k, v in before.items() if not k.startswith(prefix)
    }
    args.public_dir = "recovered"
    s3.publish_job(args, client)

    assert not any(key.startswith(prefix) for key in client.reads)
    assert prefix + "obsolete.txt" not in client.objects
    assert client.objects[prefix + "index.html"]["body"] == b"<html>new report</html>"
    assert client.objects[f"{ROOT}/history/history.json"]["body"] == b'"new trend"'
    assert len(comments) == 1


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


@pytest.mark.parametrize("group", ["dev/qa ", " dev/qa"])
def test_gitlab_rejects_outer_spaces_before_publication(publication, monkeypatch, group):
    args, client, _, comments = publication
    args.provider = "gitlab"
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", group)
    with pytest.raises(ValueError, match="group-path"):
        s3.publish_job(args, client)
    assert not client.writes
    assert not comments
    assert not gitlab_adapter.DOTENV_FILE.exists()


def test_gitlab_executor_uses_upstream_build_with_local_report_url(publication, monkeypatch):
    args, client, _, _ = publication
    args.provider = "gitlab"
    monkeypatch.setenv("ALLURE_HISTORY_BUILD_URL", "https://ci.test/parent/42")
    monkeypatch.setenv("ALLURE_HISTORY_BUILD_NAME", "Integration: browser launch")

    s3.publish_job(args, client)

    executor = json.loads(Path("allure-results/executor.json").read_text())
    assert executor["buildUrl"] == "https://ci.test/parent/42"
    assert executor["buildName"] == "Integration: browser launch"
    assert executor["buildOrder"] == "3"
    assert gitlab_adapter.DOTENV_FILE.read_text().splitlines() == [
        "ALLURE_REPORT_URL=https://reports.test/base/dev/project/browser%20name/job_3/",
        "ALLURE_REPORT_ID=3",
        "ALLURE_REPORT_GROUP=dev/project/browser name",
    ]
    assert executor["reportUrl"] == "https://reports.test/base/dev/project/browser%20name/job_3/"


def test_legacy_history_is_read_once_and_left_intact(publication, monkeypatch):
    args, client, restored, _ = publication
    for name in ("history.json", "obsolete.json"):
        del client.objects[f"{ROOT}/history/{name}"]
    client.add(f"{ROOT}/history/", b"")
    legacy = f"{ROOT}/.history/history.json"
    client.add(legacy, b'"legacy trend"')
    before = deepcopy(client.objects[legacy])

    s3.publish_job(args, client)
    assert restored == ["legacy trend"]
    assert client.objects[f"{ROOT}/history/history.json"]["body"] == b'"new trend"'
    args.public_dir = "second/public"
    monkeypatch.setenv("GITHUB_RUN_ID", "4")
    s3.publish_job(args, client)

    assert restored == ["legacy trend", "new trend"]
    assert client.objects[legacy] == before
    assert client.reads.count(legacy) == 1


def test_failed_migration_leaves_only_the_legacy_history(publication):
    args, client, _, _ = publication
    del client.objects[f"{ROOT}/history/history.json"]
    del client.objects[f"{ROOT}/history/obsolete.json"]
    legacy = f"{ROOT}/.history/history.json"
    client.add(legacy, b'"legacy"')
    before = deepcopy(client.objects[legacy])
    client.fail_key = "archive/index.html"
    with pytest.raises(RuntimeError, match="interrupted upload"):
        s3.publish_job(args, client)
    assert client.objects[legacy] == before
    assert not any(key.startswith(f"{ROOT}/history/") for key in client.objects)


def test_history_rollback_reuses_bytes_and_headers_from_the_initial_get(publication, monkeypatch):
    from unittest.mock import Mock

    args, client, _, _ = publication
    key = f"{ROOT}/history/history.json"
    client.add(key, b'"previous trend"', Metadata={"owner": "original"}, CacheControl="no-store")
    before = deepcopy(client.objects)
    get = Mock(wraps=client.get_object)
    head = Mock(wraps=client.head_object)
    monkeypatch.setattr(client, "get_object", get)
    monkeypatch.setattr(client, "head_object", head)
    client.fail_key = f"{ROOT}/latest/index.html"
    with pytest.raises(RuntimeError, match="interrupted upload"):
        s3.publish_job(args, client)
    get.assert_any_call(Bucket="reports", Key=key, IfMatch=before[key]["ETag"])
    assert client.reads.count(key) == 1
    assert not any(c.kwargs["Key"] == key for c in head.call_args_list)
    assert client.objects == before


@pytest.mark.parametrize("recover", [True, False])
def test_history_requires_a_complete_download_before_generation(publication, monkeypatch, recover):
    args, client, restored, _ = publication
    key = f"{ROOT}/history/history.json"
    before = deepcopy(client.objects)
    get = client.get_object
    bodies = []

    def interrupted(**kwargs):
        response = get(**kwargs)
        if kwargs["Key"] == key:
            if not recover or not bodies:
                response["Body"] = BytesIO(b"short")
            bodies.append(response["Body"])
        return response

    monkeypatch.setattr(client, "get_object", interrupted)
    if recover:
        s3.publish_job(args, client)
        assert restored == ["previous trend"]
        assert len(bodies) == 2
    else:
        with pytest.raises(IncompleteReadError):
            s3.publish_job(args, client)
        assert not restored and client.objects == before
    assert bodies and all(body.closed for body in bodies)


def test_history_access_error_never_starts_an_empty_history(publication, monkeypatch):
    args, client, restored, _ = publication
    client.add(f"{ROOT}/.history/history.json", b'"legacy trend"')
    before = deepcopy(client.objects)

    def deny(*args, **kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")

    monkeypatch.setattr(client, "get_object", deny)
    with pytest.raises(ClientError, match="AccessDenied"):
        s3.publish_job(args, client)
    assert not restored
    assert client.objects == before


@pytest.mark.parametrize("same_group", [False, True])
def test_concurrent_publications_use_fresh_history_and_shared_indexes(publication, monkeypatch, same_group):
    args, client, _, _ = publication
    args.provider = "gitlab"
    monkeypatch.delenv("ALLURE_HISTORY_GROUP_PATH")
    monkeypatch.setenv("ALLURE_HISTORY_LOCK_TIMEOUT", "10")
    job = local()
    monkeypatch.setenv("ENV", "parallel")
    monkeypatch.setattr(gitlab_adapter, "report_branch", lambda: job.group)
    monkeypatch.setattr(gitlab_adapter, "job_id", lambda: job.id)
    monkeypatch.setattr(s3, "output_file_path", lambda: Path(job.id + ".json"))
    monkeypatch.setattr(gitlab_adapter, "comment_mr", lambda: None)
    monkeypatch.setattr(gitlab_adapter, "write_dotenv", lambda: None)
    atomic = Lock()
    put = client.put_object
    contended = Event()
    generating = Event()
    uploads = Barrier(2, timeout=5)

    def put_object(**kwargs):
        if not same_group and kwargs["Key"].endswith(("/data/log.txt", "/history/history.json")):
            # Snapshot assets and group trends must both transfer outside the navigation lock.
            uploads.wait()
        with atomic:
            if s3.GROUP_LOCKS in kwargs["Key"] and kwargs["Key"] in client.objects:
                contended.set()
            return put(**kwargs)

    monkeypatch.setattr(client, "put_object", put_object)

    def generate(*, public_dir, **kwargs):
        group = public_dir / "parallel" / job.group
        snapshot = group / ("job_" + job.id)
        (snapshot / "data").mkdir(parents=True)
        (snapshot / "data/log.txt").write_text(job.id)
        (snapshot / "index.html").write_text("report")
        (snapshot / ".modified_at").write_text(f"2026-01-0{job.id}T00:00:00Z")
        history = group / "history/history.json"
        previous = history.read_text() if history.exists() else ""
        if job.id == "1":
            generating.set()
            if same_group:
                assert contended.wait(5)
        history.parent.mkdir(exist_ok=True)
        history.write_text(previous + job.id)
        s3.output_file_path().write_text(json.dumps({
            "snapshot_dir": str(snapshot), "report_url": "https://reports.test/" + job.id,
        }))

    monkeypatch.setattr(gitlab_adapter, "build_report", generate)

    def publish(number, name):
        job.id, job.group = number, name
        config = argparse.Namespace(**vars(args))
        config.public_dir = "public-" + number
        s3.publish_job(config, client)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(publish, "1", "one")
        assert generating.wait(5)
        second = pool.submit(publish, "2", "one" if same_group else "two")
        first.result()
        second.result()

    root = "archive/parallel/"
    assert not any(key.endswith(s3.LOCK_NAME) or key.startswith("archive/" + s3.LOCK_DIR + "/") for key in client.objects)
    assert b'href="one/"' in client.objects[root + "index.html"]["body"]
    if same_group:
        assert client.objects[root + "one/history/history.json"]["body"] == b"12"
        assert b"../job_2/" in client.objects[root + "one/latest/index.html"]["body"]
        assert root + "one/job_1/index.html" in client.objects
    else:
        assert b'href="two/"' in client.objects[root + "index.html"]["body"]
        for name, run in (("one", "1"), ("two", "2")):
            assert client.objects[root + name + "/history/history.json"]["body"] == run.encode()
            assert root + name + "/job_" + run + "/index.html" in client.objects


@pytest.mark.parametrize("replacement, error", [(b"other redirect", "PreconditionFailed"), (None, "NoSuchKey")])
def test_latest_backup_pins_retries_after_a_short_read(publication, monkeypatch, replacement, error):
    args, client, _, comments = publication
    key = f"{ROOT}/latest/index.html"
    client.add(key, b"old redirect")
    before = deepcopy(client.objects)
    get = client.get_object

    def interrupt(**kwargs):
        response = get(**kwargs)
        if kwargs["Key"] == key and client.reads.count(key) == 1:
            response["Body"] = BytesIO(b"short")
            if replacement is None:
                del client.objects[key]
            else:
                client.add(key, replacement)
        return response

    monkeypatch.setattr(client, "get_object", interrupt)
    with pytest.raises(ClientError, match=error):
        s3.publish_job(args, client)
    assert ("put", key) not in client.writes
    assert client.objects.get(key, {}).get("body") == replacement
    del before[key]
    assert {k: v for k, v in client.objects.items() if k != key} == before
    assert not comments


@pytest.mark.parametrize("key", [f"{ROOT}/history/history.json", f"{ROOT}/index.html", f"{ROOT}/latest/index.html"])
def test_partial_publication_restores_previous_trends(publication, key):
    args, client, _, comments = publication
    trend = f"{ROOT}/history/history.json"
    client.add(trend, b'"previous trend"', ContentType="application/json",
               CacheControl="no-store", Metadata={"owner": "original"})
    before = deepcopy(client.objects[trend])
    alias = f"{ROOT}/latest/index.html"
    client.add(alias, b"old redirect", ContentType="text/html", CacheControl="no-store",
               Metadata={"owner": "original"}, WebsiteRedirectLocation="/old/")
    redirect = deepcopy(client.objects[alias])
    client.add("archive/index.html", b"old index")
    client.fail_after_write = True
    client.fail_key = key
    with pytest.raises(RuntimeError, match="lost upload response"):
        s3.publish_job(args, client)
    assert client.objects[trend] == before
    assert client.reads.count(trend) == 1
    assert f"{ROOT}/job_2/index.html" in client.objects
    assert client.objects[alias] == redirect
    assert client.objects["archive/index.html"]["body"] == b"old index"
    assert not comments


def test_failed_retry_finishes_rollback_before_releasing_navigation_lock(publication, monkeypatch):
    args, client, _, _ = publication
    entry = f"{ROOT}/job_3/index.html"
    trend = f"{ROOT}/history/history.json"
    client.add(entry, b"existing report")
    client.add("archive/index.html", b"existing navigation")
    client.fail_after_write = True
    client.fail_key = "archive/index.html"
    delete = client.delete_object
    observed = []

    def unlock(**kwargs):
        if kwargs["Key"] == PARENT_LOCK:
            observed.append([client.objects[key]["body"] for key in (entry, trend, "archive/index.html")])
        return delete(**kwargs)

    monkeypatch.setattr(client, "delete_object", unlock)
    with pytest.raises(RuntimeError, match="lost upload response"):
        s3.publish_job(args, client)
    assert observed == [[b"<html>new report</html>", b'"previous trend"', b"existing navigation"]]


def test_failed_s3_commit_never_exports_a_report(publication):
    args, client, _, _ = publication
    args.provider = "gitlab"
    gitlab_adapter.DOTENV_FILE.write_text("ALLURE_REPORT_URL=stale")
    client.fail_key = "archive/index.html"
    with pytest.raises(RuntimeError, match="interrupted upload"):
        s3.publish_job(args, client)
    assert gitlab_adapter.OUTPUT_FILE.exists()
    assert not gitlab_adapter.DOTENV_FILE.exists()


def test_refresh_after_publish_preserves_all_jobs_and_the_latest_by_time(publication, monkeypatch):
    args, client, _, _ = publication
    client.add(f"{ROOT}/job_2/.modified_at", b"2099-01-01T00:00:00Z")
    original = client.delete_object
    refreshed = []

    def unlock(**kwargs):
        result = original(**kwargs)
        if kwargs["Key"] == GROUP_LOCK and not refreshed:
            assert f"{ROOT}/job_2/index.html" in client.objects
            assert f"{ROOT}/job_2/data/log.txt" in client.objects
            refreshed.append(True)
            preview = s3.prepare(argparse.Namespace(s3_uri=args.s3_uri, public_url=args.public_url,
                                                    public_title=args.public_title, output_dir="refresh"), client)
            s3.publish_navigation(preview, client)
        return result

    monkeypatch.setattr(client, "delete_object", unlock)
    s3.publish_job(args, client)
    assert refreshed
    assert b"job_2/" in client.objects[f"{ROOT}/index.html"]["body"]
    assert b"job_2/" in client.objects[f"{ROOT}/latest/index.html"]["body"]
    assert f"{ROOT}/job_2/index.html" in client.objects


@pytest.mark.parametrize("after_delete", [False, True])
def test_failed_unlock_never_rolls_back_visible_job(publication, monkeypatch, after_delete):
    args, client, _, _ = publication
    original = client.delete_object

    def interrupt(**kwargs):
        if kwargs["Key"] == PARENT_LOCK:
            if after_delete:
                original(**kwargs)
            raise RuntimeError("unlock failed")
        return original(**kwargs)

    monkeypatch.setattr(client, "delete_object", interrupt)
    with pytest.raises(RuntimeError, match="unlock failed"):
        s3.publish_job(args, client)
    assert all(f"{ROOT}/job_{i}/index.html" in client.objects for i in (1, 2))
    assert f"{ROOT}/history/obsolete.json" not in client.objects
    assert b"job_3/" in client.objects[f"{ROOT}/latest/index.html"]["body"]
    assert f"{ROOT}/job_3/index.html" in client.objects
    assert client.objects[f"{ROOT}/history/history.json"]["body"] == b'"new trend"'


def test_invalid_s3_client_clears_stale_dotenv(publication, monkeypatch):
    import boto3

    def invalid(service):
        raise ValueError("Invalid endpoint")

    args, _, _, _ = publication
    gitlab_adapter.DOTENV_FILE.write_text("ALLURE_REPORT_URL=stale")
    monkeypatch.setattr(boto3, "Session", lambda: SimpleNamespace(client=invalid))
    assert s3.main(["publish-job", "--provider", "gitlab", "--s3-uri", args.s3_uri,
                    "--public-url", args.public_url]) == 1
    assert not gitlab_adapter.DOTENV_FILE.exists()


def test_preflight_does_not_depend_on_parent_group_retention(publication, monkeypatch):
    args, client, _, _ = publication
    parent = "archive/dev/project/job_1/index.html"
    client.add(parent, b"old parent report")
    build = github_adapter.build_report

    def retire_parent(**kwargs):
        build(**kwargs)
        del client.objects[parent]

    monkeypatch.setattr(github_adapter, "build_report", retire_parent)
    s3.publish_job(args, client)
    assert b"job_1/" not in client.objects["archive/dev/project/index.html"]["body"]
    assert f"{ROOT}/job_3/index.html" in client.objects


def test_publisher_does_not_issue_deletes_for_old_reports(publication):
    args, client, _, _ = publication
    s3.publish_job(args, client)
    assert not any(key.startswith((f"{ROOT}/job_1/", f"{ROOT}/job_2/"))
                   for operation, key in client.writes if operation == "delete")


def test_refresh_during_retry_cannot_observe_uncommitted_report_dates(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("REPORTS_TO_KEEP", "2")
    for number in (1, 2, 3, 4):
        client.add(f"{ROOT}/job_{number}/index.html", b"report")
        client.add(f"{ROOT}/job_{number}/.modified_at", f"200{number}-01-01T00:00:00Z".encode())
    put = client.put_object
    refreshed = False

    def before_commit(**kwargs):
        nonlocal refreshed
        if kwargs["Key"] == PARENT_LOCK and not refreshed:
            refreshed = True
            assert client.objects[f"{ROOT}/job_3/.modified_at"]["body"].startswith(b"2003")
            preview = s3.prepare(argparse.Namespace(s3_uri=args.s3_uri, public_url=args.public_url,
                                                    public_title=args.public_title, output_dir="refresh"), client)
            # An older writer can still submit a preview while this group is locked.
            for page in ("index.html", "latest/index.html"):
                client.add(f"{ROOT}/{page}", (preview.public / GROUP / page).read_bytes())
            client.fail_key = "archive/index.html"
        return put(**kwargs)

    monkeypatch.setattr(client, "put_object", before_commit)
    with pytest.raises(RuntimeError, match="interrupted upload"):
        s3.publish_job(args, client)
    assert refreshed
    assert not client.objects[f"{ROOT}/job_3/.modified_at"]["body"].startswith(b"2003")
    assert b"job_4/" in client.objects[f"{ROOT}/latest/index.html"]["body"]
    metadata = client.objects[f"{ROOT}/index.html"]["body"]
    assert embedded(metadata)["latest"]["path"] == "job_4"


def test_sibling_can_finish_indexing_a_legacy_group_during_preflight(publication, monkeypatch):
    args, client, _, _ = publication
    build = github_adapter.build_report
    lock = PARENT_LOCK
    metadata = f"{ROOT}/" + gui.NAVIGATION_METADATA_FILENAME

    def start_index(**kwargs):
        build(**kwargs)
        client.add(lock, b"sibling")
        client.add(f"{ROOT}/index.html", b"legacy navigation")

    def finish_index(_delay):
        assert client.objects[lock]["body"] == b"sibling"
        client.add(metadata, b'{"version":1,"latest":null}')
        del client.objects[lock]

    monkeypatch.setattr(github_adapter, "build_report", start_index)
    monkeypatch.setattr(s3, "sleep", finish_index)
    s3.publish_job(args, client)
    assert b"job_3/" in client.objects[f"{ROOT}/index.html"]["body"]
    assert lock not in client.objects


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

def test_gitlab_legacy_history_is_batched_and_report_link_is_exported(publication):
    args, client, restored, _ = publication
    args.provider = "gitlab"
    for name in ("history.json", "obsolete.json"):
        key = f"{ROOT}/history/{name}"
        client.objects[f"{ROOT}/.history/{name}"] = client.objects.pop(key)
    s3.publish_job(args, client)
    assert restored == ["previous trend"]
    assert {cmd[-2] for cmd in client.batches[0]} == {
        f"s3://reports/{ROOT}/.history/{name}.json" for name in ("history", "obsolete")
    }
    assert client.objects[f"{ROOT}/.history/history.json"]["body"] == b'"previous trend"'
    assert "job_3" in embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"]
    assert "ALLURE_REPORT_ID=3" in gitlab_adapter.DOTENV_FILE.read_text()


@pytest.mark.parametrize("old_limit", [None, "1"])
def test_s3_keeps_thirty_reports_and_accepts_a_late_job(publication, monkeypatch, old_limit):
    args, client, _, _ = publication
    for i in range(3, 32):
        client.add(f"{ROOT}/job_{i}/index.html", b"existing")
    del client.objects[f"{ROOT}/job_1/index.html"], client.objects[f"{ROOT}/job_1/data/log.txt"]
    if old_limit is None:
        monkeypatch.delenv("REPORTS_TO_KEEP")
    else:
        monkeypatch.setenv("REPORTS_TO_KEEP", old_limit)
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    before = {k: v for k, v in client.objects.items() if "/job_" in k}
    s3.publish_job(args, client)
    assert all(client.objects[k] == v for k, v in before.items())
    assert len(embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"]) == 31


@pytest.mark.parametrize(("fmt", "sha", "suffix"), [
    ("datetime", "abcde", ""), ("datetime-hash", "Ab12ef", "-Ab12ef"),
    ("datetime-hash", "", ""),
])
@pytest.mark.parametrize("lost", ["index.html", ".modified_at"])
@pytest.mark.parametrize("provider", ["gitlab", "github"])
def test_dated_retry_after_refresh_keeps_identity_and_url(publication, monkeypatch, fmt, sha, suffix, lost, provider):
    args, client, _, _ = publication
    args.provider = provider
    monkeypatch.setenv("ALLURE_HISTORY_JOB_ID", "901")
    monkeypatch.setenv("ALLURE_REPORT_NAME_FORMAT", fmt)
    monkeypatch.setenv("ALLURE_UPSTREAM_SHA", sha)
    Path("jobid").write_text("901")
    s3.publish_job(args, client)
    result = json.loads(gitlab_adapter.OUTPUT_FILE.read_text())
    name = result["report_name"]
    assert gui.report_datetime(Path(name)) and name[19:] == suffix
    assert result["report_id"] == "901" and result["report_url"].endswith("/" + name + "/")
    outputs = Path("outputs") if provider == "github" else gitlab_adapter.DOTENV_FILE
    assert result["report_url"] in outputs.read_text()
    original = embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"][name]
    del client.objects[f"{ROOT}/index.html" if lost == "index.html" else f"{ROOT}/{name}/.modified_at"]
    preview = s3.prepare(argparse.Namespace(s3_uri=args.s3_uri, public_url=args.public_url,
                                            public_title="refresh", output_dir="refresh"), client)
    s3.publish_navigation(preview, client)
    row = embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"][name]
    assert row["report_id"] == "901"
    assert row["modified_at"] == original["modified_at"]
    monkeypatch.setenv("CI_JOB_ID", "99")
    monkeypatch.setenv("ALLURE_UPSTREAM_SHA", "ffff")
    args.public_dir = "retry"
    s3.publish_job(args, client)
    assert json.loads(gitlab_adapter.OUTPUT_FILE.read_text())["report_url"] == result["report_url"]
    assert len(embedded(client.objects[f"{ROOT}/index.html"]["body"])["reports"]) == 3


def test_new_dated_report_does_not_replace_partial_upload(publication, monkeypatch):
    import report_paths
    args, client, _, _ = publication
    args.provider = "gitlab"
    monkeypatch.setenv("ALLURE_REPORT_NAME_FORMAT", "datetime")
    stamps = iter(["2026-01-02_10-10-10", "2026-01-02_10-10-11"])
    monkeypatch.setattr(report_paths, "report_timestamp", lambda: next(stamps))
    monkeypatch.setattr(report_paths, "sleep", lambda delay: None)
    partial = f"{ROOT}/2026-01-02_10-10-10/data/old"
    client.add(partial, b"preserve")
    s3.publish_job(args, client)
    assert client.objects[partial]["body"] == b"preserve"
    assert f"{ROOT}/2026-01-02_10-10-11/index.html" in client.objects
    assert b"10-10-10" not in client.objects[f"{ROOT}/index.html"]["body"]


def test_existing_namespace_never_touches_ancestors_or_parent_lock(publication, monkeypatch):
    args, client, _, _ = publication
    args.provider = "gitlab"
    s3.publish_job(args, client)
    client.reads.clear()
    client.writes.clear()
    client.listings.clear()
    heads = []
    head = client.head_object
    def track(**kw):
        heads.append(kw["Key"])
        return head(**kw)
    monkeypatch.setattr(client, "head_object", track)
    monkeypatch.setenv("CI_JOB_ID", "77")
    client.add(PARENT_LOCK, b"unrelated structure change")
    monkeypatch.setenv("ALLURE_HISTORY_S3_LOCK_TIMEOUT", "0")
    args.public_dir = "next"
    s3.publish_job(args, client)
    assert all(key.startswith(ROOT + "/") or key == "archive/" + s3.LOCK_NAME for key in heads + client.reads)
    assert all(key.startswith(ROOT + "/") for key, _ in client.listings)
    assert all(key.startswith(ROOT + "/") or key == GROUP_LOCK for _, key in client.writes)
    assert b"job_77/" in client.objects[f"{ROOT}/index.html"]["body"]


def test_new_sibling_keeps_the_saved_project_default(publication, monkeypatch):
    args, client, _, _ = publication
    monkeypatch.setenv("ALLURE_DEFAULT_NS", "main")
    for job, branch in ((3, "main"), (4, "feature")):
        args.public_dir = branch
        monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", "dev/project/" + branch)
        monkeypatch.setenv("GITHUB_RUN_ID", str(job))
        s3.publish_job(args, client)
        monkeypatch.setenv("ALLURE_DEFAULT_NS", "master")
    project = client.objects["archive/dev/project/index.html"]["body"]
    assert embedded(project)["default_namespace"] == "main"
    assert b"job_3" not in project
    assert b"../main/latest/" in client.objects["archive/dev/project/latest/index.html"]["body"]
    assert b"project/latest/" in client.objects["archive/dev/index.html"]["body"]


def test_s3_format_argument_takes_precedence_over_environment(publication, monkeypatch):
    _, client, *_ = publication
    monkeypatch.setenv("ALLURE_REPORT_NAME_FORMAT", "job")
    args = s3.parser().parse_args(["publish-job", "--provider", "gitlab", "--s3-uri", "s3://reports/archive",
                                   "--public-url", "https://reports.test", "--report-name-format", "datetime"])
    s3.publish_job(args, client)
    name = json.loads(gitlab_adapter.OUTPUT_FILE.read_text())["report_name"]
    assert gui.report_datetime(Path(name))


def test_sidecar_delete_failure_never_unpublishes_a_linked_report(publication, monkeypatch):
    args, client, *_ = publication
    sidecar = f"{ROOT}/" + gui.NAVIGATION_METADATA_FILENAME
    client.add(sidecar, b'{"version":1,"modified_at":"","latest":null}', **s3.navigation_headers(sidecar))
    delete = client.delete_object

    def interrupt(**kwargs):
        if kwargs["Key"] == sidecar:
            raise RuntimeError("sidecar busy")
        return delete(**kwargs)

    monkeypatch.setattr(client, "delete_object", interrupt)
    with pytest.raises(RuntimeError, match="sidecar busy"):
        s3.publish_job(args, client)
    assert sidecar in client.objects
    assert b"job_3/" in client.objects[f"{ROOT}/latest/index.html"]["body"]
    assert client.objects[f"{ROOT}/job_3/index.html"]["body"] == b"<html>new report</html>"
    assert client.objects[f"{ROOT}/history/history.json"]["body"] == b'"new trend"'
    assert not any(key.endswith(s3.LOCK_NAME) or key.startswith("archive/" + s3.LOCK_DIR + "/") for key in client.objects)


def test_uncoordinated_dated_run_during_generation_cannot_be_overwritten(publication, monkeypatch):
    args, client, *_ = publication
    build = github_adapter.build_report
    key = f"{ROOT}/2026-03-01_01-02-03-abcd/index.html"

    def concurrent_report(**kwargs):
        build(**kwargs)
        client.add(key, b"concurrent report")

    monkeypatch.setattr(github_adapter, "build_report", concurrent_report)
    with pytest.raises(RuntimeError, match="report set changed"):
        s3.publish_job(args, client)
    assert client.objects[key]["body"] == b"concurrent report"
    assert all(key in {GROUP_LOCK, PARENT_LOCK} for _, key in client.writes)


def test_warm_report_rows_are_validated_once_per_version(publication, monkeypatch):
    import s3_tree
    from unittest.mock import Mock

    args, client, _, _ = publication
    s3.publish_job(args, client)
    args.public_dir = "next/public"
    args.provider = "gitlab"
    monkeypatch.setenv("CI_JOB_ID", "4")
    validate = Mock(wraps=s3_tree.valid_row)
    monkeypatch.setattr(s3_tree, "valid_row", validate)
    s3.publish_job(args, client)
    assert validate.call_count == 3


@pytest.mark.parametrize("target", ["dev/project", GROUP + "/extra"])
def test_registration_cannot_overlap_an_existing_namespace(publication, monkeypatch, target):
    args, client, _, _ = publication
    s3.publish_job(args, client)
    before = deepcopy(client.objects)
    monkeypatch.setenv("ALLURE_HISTORY_GROUP_PATH", target)
    args.public_dir = "new/public"
    with pytest.raises(ValueError, match="Overlapping"):
        s3.publish_job(args, client)
    assert client.objects == before


@pytest.mark.parametrize("published", [False, True])
def test_retry_replaces_all_files_under_the_report_name(publication, published):
    args, client, _, _ = publication
    if published:
        s3.publish_job(args, client)
    obsolete = [
        "job_5/index.html", "job_5/app.js", "2026-03-01_00-00-00/data/tmp",
        "branch/job_5/index.html", "plugins/job_5/index.html", "plugins/job_status/plugin.js",
    ]
    for path in obsolete:
        client.add(f"{ROOT}/job_3/{path}", b"old asset")
    args.public_dir = "retry"
    s3.publish_job(args, client)
    for path in obsolete:
        assert f"{ROOT}/job_3/{path}" not in client.objects
    assert client.objects[f"{ROOT}/job_3/index.html"]["body"] == b"<html>new report</html>"


def test_direct_retry_uses_the_marker_when_index_lacks_the_id(publication, monkeypatch):
    from unittest.mock import Mock

    args, client, _, _ = publication
    args.provider = "gitlab"
    monkeypatch.setenv("ALLURE_REPORT_NAME_FORMAT", "datetime")
    s3.publish_job(args, client)
    key = f"{ROOT}/index.html"
    name = json.loads(gitlab_adapter.OUTPUT_FILE.read_text())["report_name"]
    page = client.objects[key]["body"]
    client.add(key, page.replace(b',"report_id":"3"', b""))
    assert "report_id" not in embedded(client.objects[key]["body"])["reports"][name]
    head = Mock(wraps=client.head_object)
    monkeypatch.setattr(client, "head_object", head)
    args.public_dir = "retry"
    s3.publish_job(args, client)
    assert json.loads(gitlab_adapter.OUTPUT_FILE.read_text())["report_name"] == name
    entry = f"{ROOT}/{name}/index.html"
    checks = [call.kwargs for call in head.call_args_list if call.kwargs["Key"] == entry]
    assert len(checks) == 2
    assert "IfMatch" not in checks[0] and "IfMatch" in checks[1]


def test_warm_gitlab_publish_skips_legacy_dated_reports_without_ids(publication, monkeypatch):
    args, client, _, _ = publication
    args.provider = "gitlab"
    prefix = f"{ROOT}/2020-01-02_03-04-05/"
    client.add(prefix + "index.html", b"legacy")
    s3.publish_job(args, client)
    client.reads.clear()
    client.listings.clear()
    from unittest.mock import Mock
    head = Mock(wraps=client.head_object)
    monkeypatch.setattr(client, "head_object", head)
    args.public_dir = "next"
    monkeypatch.setenv("CI_JOB_ID", "4")
    s3.publish_job(args, client)
    assert not any(key.startswith(prefix) for key in client.reads)
    assert not any(call.kwargs["Key"].startswith(prefix) for call in head.call_args_list)
    assert not any(key.startswith(prefix) for key, _ in client.listings)


@pytest.mark.parametrize("marker", [None, b"2025-01-01T00:00:00Z\n", b"2025-01-01T00:00:00Z\n\nfiles_sha256=stale\n"])
def test_retry_prunes_leftovers_only_inside_the_owned_report(publication, marker):
    args, client, _, _ = publication
    prefix = f"{ROOT}/job_3/"
    client.add(prefix + "index.html", b"previous report")
    if marker is not None:
        client.add(prefix + ".modified_at", marker)
    leftover = prefix + "data/attachments/job_5/obsolete.log"
    other = f"{ROOT}/job_30/data/attachments/obsolete.log"
    client.add(leftover, b"interrupted upload")
    client.add(other, b"keep")

    s3.publish_job(args, client)

    assert leftover not in client.objects
    assert client.objects[other]["body"] == b"keep"
    assert client.writes.index(("put", f"{ROOT}/index.html")) < client.writes.index(("delete", leftover))
    assert b"files_sha256=" not in client.objects[prefix + ".modified_at"]["body"]
