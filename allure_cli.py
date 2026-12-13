"""Select the Allure 2 command for one report without modifying the installed CLI."""

from contextlib import contextmanager
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from urllib.request import urlopen


MAVEN = "https://repo.maven.apache.org/maven2/io/qameta/allure/allure-commandline"


@contextmanager
def allure_command(command: str, version: str):
    if not version:
        yield command
        return
    if not re.fullmatch(r"2\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version):
        raise ValueError("allure-version must be an exact Allure 2.x.y version, e.g. 2.46.2")

    installed = subprocess.check_output([command, "--version"], text=True).strip()
    if installed == version:
        print(f"Generating report with installed Allure CLI {installed}.", flush=True)
        yield command
        return

    print(f"Downloading Allure CLI {version} from Maven Central.", flush=True)
    url = f"{MAVEN}/{version}/allure-commandline-{version}.tgz"
    with TemporaryDirectory(prefix="allure-cli-") as directory:
        archive = Path(directory) / "allure.tgz"
        try:
            with urlopen(url + ".sha256", timeout=30) as response:
                checksum = response.read(128).strip()
            with urlopen(url, timeout=120) as response, archive.open("wb") as target:
                shutil.copyfileobj(response, target)
            with archive.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest().encode() != checksum:
                    raise ValueError(f"SHA-256 mismatch for Allure CLI {version}")
            with tarfile.open(archive, "r:gz") as package:
                package.extractall(directory, filter="data")
        except (OSError, tarfile.TarError) as error:
            raise RuntimeError(f"Cannot install Allure CLI {version}: {error}") from error
        downloaded = str(Path(directory) / f"allure-{version}" / "bin" / "allure")
        actual = subprocess.check_output([downloaded, "--version"], text=True).strip()
        if actual != version:
            raise RuntimeError(f"Requested Allure CLI {version}, downloaded {actual}")
        print(f"Generating report with downloaded Allure CLI {actual}.", flush=True)
        yield downloaded
