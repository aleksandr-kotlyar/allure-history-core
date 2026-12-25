import shlex
import subprocess
from types import SimpleNamespace

import pytest
from botocore.credentials import Credentials

from s3_transfer import ReportTransfers


def test_batch_preserves_literal_paths_headers_and_temporary_credentials(tmp_path, monkeypatch):
    client = SimpleNamespace(meta=SimpleNamespace(
        endpoint_url="https://s3.example.test", region_name="eu-west-1",
        config=SimpleNamespace(s3={"addressing_style": "virtual"}),
    ))
    credentials = Credentials("test-access", "test-secret", "test-session-token")
    transfers = ReportTransfers(client, "reports", credentials)
    monkeypatch.setenv("S3_ENDPOINT_URL", "https://wrong.test")
    monkeypatch.setenv("AWS_PROFILE", "other")
    calls = []

    def run(command, *, env, input, check, encoding):
        assert check and encoding == "utf-8"
        assert env["S3_ADDRESSING_STYLE"] == "virtual"
        assert env["S3_ENDPOINT_URL"] == client.meta.endpoint_url
        assert env["AWS_REGION"] == client.meta.region_name
        assert "AWS_PROFILE" not in env
        assert env["AWS_ACCESS_KEY_ID"] == "test-access"
        assert env["AWS_SECRET_ACCESS_KEY"] == "test-secret"
        assert env["AWS_SESSION_TOKEN"] == "test-session-token"
        assert "test-secret" not in str(command) + input
        calls.append([shlex.split(line) for line in input.splitlines()])

    monkeypatch.setattr(subprocess, "run", run)
    prefix = "team/QA's [test] + проверка/"
    names = ["a *?.html", "b/data.json.gz"]
    transfers.copy_files(tmp_path, prefix, names, upload=True)
    transfers.copy_files(tmp_path, prefix, names, upload=False)
    uploads, downloads = calls
    assert uploads[0][:-2] == ["cp", "--raw", "--content-type", "text/html; charset=utf-8",
                              "--cache-control", "no-cache"]
    assert uploads[1][:-2] == ["cp", "--raw", "--content-type", "application/json",
                              "--content-encoding", "gzip"]
    for i, name in enumerate(names):
        uri = "s3://reports/" + prefix + name
        assert uploads[i][-2:] == [str(tmp_path / name), uri]
        assert downloads[i] == ["cp", "--raw", uri, str(tmp_path / name)]


@pytest.mark.parametrize("name", ["../outside", "a\nb", "a\rb"])
def test_invalid_batch_path_is_rejected_before_starting_any_transfer(tmp_path, name, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected transfer"))
    with pytest.raises(ValueError):
        ReportTransfers(None, "reports", None).copy_files(tmp_path, "prefix/", ["a", name], upload=True)


def test_batch_rejects_line_breaks_in_local_directory_before_transfer(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected transfer"))
    with pytest.raises(ValueError, match="line breaks"):
        ReportTransfers(None, "reports", None).copy_files(
            tmp_path / "one\ntwo", "prefix/", ["a", "b"], upload=True,
        )
