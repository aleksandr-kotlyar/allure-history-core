import hashlib
from io import BytesIO
from pathlib import Path
import tarfile

import pytest

import allure_cli


@pytest.mark.parametrize("version", ["", "2.46.2"])
def test_bundled_cli_never_downloads(monkeypatch, version):
    monkeypatch.setattr(allure_cli, "urlopen", lambda *a, **kw: pytest.fail("unexpected download"))
    monkeypatch.setattr(allure_cli.subprocess, "check_output", lambda *a, **kw: "2.46.2\n")
    with allure_cli.allure_command("allure", version) as command:
        assert command == "allure"


@pytest.mark.parametrize("version", ["latest", "3.0.0", "2.42", "2.42.x", "2.42.0-rc", "2.42.0/other"])
def test_rejects_non_release_versions(version):
    with pytest.raises(ValueError, match="allure-version"):
        with allure_cli.allure_command("allure", version):
            pytest.fail("invalid version selected")


def test_different_version_is_installed_for_one_report(monkeypatch):
    archive = BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as package:
        cli = tarfile.TarInfo("allure-2.42.0/bin/allure")
        cli.mode = 0o755
        package.addfile(cli)
    data = archive.getvalue()
    url = f"{allure_cli.MAVEN}/2.42.0/allure-commandline-2.42.0.tgz"
    files = {url: data, url + ".sha256": hashlib.sha256(data).hexdigest().encode()}
    monkeypatch.setattr(allure_cli, "urlopen", lambda url, timeout: BytesIO(files[url]))
    checked = []

    def version(args, text):
        assert args[1:] == ["--version"]
        checked.append(args[0])
        return "2.46.2" if args[0] == "allure" else downloaded_version

    monkeypatch.setattr(allure_cli.subprocess, "check_output", version)
    downloaded_version = "2.42.0"
    with allure_cli.allure_command("allure", "2.42.0") as command:
        assert Path(command).is_file()
        assert command.endswith("/allure-2.42.0/bin/allure")
        assert checked == ["allure", command]
    assert not Path(command).exists()

    downloaded_version = "2.41.0"
    with pytest.raises(RuntimeError, match="Requested Allure CLI 2.42.0, downloaded 2.41.0"):
        with allure_cli.allure_command("allure", "2.42.0"):
            pytest.fail("wrong version used")

    files[url] = b"corrupted"
    with pytest.raises(ValueError, match="SHA-256"):
        with allure_cli.allure_command("allure", "2.42.0"):
            pytest.fail("corrupted archive used")


def test_unavailable_version_does_not_fall_back(monkeypatch):
    def offline(url, timeout):
        raise OSError("offline")

    monkeypatch.setattr(allure_cli, "urlopen", offline)
    monkeypatch.setattr(allure_cli.subprocess, "check_output", lambda *a, **kw: "2.46.2\n")
    with pytest.raises(RuntimeError, match="Cannot install Allure CLI 2.42.0"):
        with allure_cli.allure_command("allure", "2.42.0"):
            pytest.fail("unexpected fallback")
